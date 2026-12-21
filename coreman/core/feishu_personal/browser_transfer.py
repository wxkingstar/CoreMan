"""Stream between a node's verified workspace and MCP. The model only gets metadata."""

from __future__ import annotations

import base64
import hashlib
import re
import uuid
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from coreman.core.db.models import AssistantTranscript, RelayServer
from coreman.core.feishu_personal.policy import Scope
from coreman.core.relay.agent_client import AgentError, call_agent

NODE_BLOCK = 1 << 20
PART = 4 << 20
LIMIT = 200 << 20
LEGACY_LIMIT = 20 << 20


def error_code(body: object, fallback: str) -> str:
    if isinstance(body, dict):
        reason = body.get("error_code")
        if isinstance(reason, str) and re.fullmatch("[a-z_]{3,64}", reason):
            return reason
    return fallback


def failure(exc: Exception, fallback: str) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        with suppress(ValueError):
            return error_code(exc.response.json(), fallback)
    return fallback


async def workspace_for(
    session: AsyncSession, scope: Scope, sid: uuid.UUID, path: str
) -> Workspace:
    relay = await session.get(RelayServer, scope.bot.relay_server_id)
    if not relay or not relay.is_active or not relay.runtime_node_id:
        raise ValueError("transfer_client_required")
    binding = {"bot_id": str(scope.bot.id), "working_dir": scope.bot.working_dir}
    if scope.bot.kind == "assistant":
        ticket = await session.scalar(
            select(AssistantTranscript.pending_transfer).where(
                AssistantTranscript.bot_id == scope.bot.id,
                AssistantTranscript.session_id == sid,
                AssistantTranscript.pending_node_id == relay.runtime_node_id,
            )
        )
        if not ticket:
            raise ValueError("transfer_client_required")
        binding["assistant_turn"] = ticket.hex
    return Workspace(relay, binding, path)


@dataclass
class Workspace:
    relay: RelayServer
    binding: dict[str, str]
    path: str

    async def _call(self, action: str, **params: Any) -> dict[str, Any]:
        return await call_agent(
            self.relay,
            None,
            "workspace-personal",
            {**self.binding, "path": self.path, "action": action, **params},
        )

    async def prepare(self, upload: bool) -> dict[str, Any]:
        return await self._call("inspect" if upload else "check")

    async def read_block(self, meta: dict[str, Any], offset: int, limit: int) -> bytes:
        size = meta["size"]
        buf = bytearray()
        for pos in range(offset, min(size, offset + limit), NODE_BLOCK):
            length = min(NODE_BLOCK, size - pos)
            chunk = await self._call("read", version=meta["version"], offset=pos, length=length)
            raw = base64.b64decode(chunk["data"], validate=True)
            if len(raw) != length:
                raise ValueError("source_changed")
            buf.extend(raw)
        return bytes(buf)

    async def legacy_upload(self, meta: dict[str, Any]) -> str:
        if not 0 < meta["size"] <= LEGACY_LIMIT:
            raise ValueError("invalid_size")
        raw = await self.read_block(meta, 0, LEGACY_LIMIT)
        if hashlib.sha256(raw).hexdigest() != meta["sha256"]:
            raise ValueError("source_changed")
        return base64.b64encode(raw).decode()

    async def write_block(self, transfer: str, offset: int, block: bytes) -> None:
        for at in range(0, len(block), NODE_BLOCK):
            await self._call(
                "write",
                transfer_id=transfer,
                offset=offset + at,
                data=base64.b64encode(block[at : at + NODE_BLOCK]).decode(),
            )

    async def publish(
        self,
        client: httpx.AsyncClient,
        results: dict[str, dict[str, Any]],
        meta: dict[str, Any],
    ) -> dict[str, dict[str, Any]]:
        """One read per block. A destination that failed never masks the other's outcome."""
        size, sha = meta["size"], meta["sha256"]
        targets: dict[str, tuple[str, set[int]]] = {}
        for key, reply in results.items():
            if reply.get("state") != "receiving":
                continue
            job = reply.get("job_id")
            if not isinstance(job, str) or not re.fullmatch("[A-Za-z0-9_-]{1,128}", job):
                results[key] = {"error": "invalid_job"}
                continue
            base = f"file-transfers/{job}/"
            try:
                manifest = (await client.get(base + "manifest")).raise_for_status().json()
                if (
                    manifest["direction"] != "upload"
                    or manifest["part_size"] != PART
                    or manifest["size"] != size
                    or manifest["sha256"] != sha
                    or not 0 <= size <= LIMIT
                ):
                    raise ValueError("invalid_manifest")
                targets[key] = (base, set(manifest.get("received") or []))
            except (ValueError, KeyError, httpx.HTTPError) as exc:
                results[key] = {"error": failure(exc, "transfer_unavailable"), "job_id": job}
        for offset in range(0, size, PART):
            n = offset // PART
            pending = [k for k, (_, received) in targets.items() if n not in received]
            if not pending:
                continue
            try:
                buf = await self.read_block(meta, offset, PART)
            except (ValueError, AgentError, KeyError):
                for key in targets:
                    results[key] = {"error": "source_changed", "job_id": results[key]["job_id"]}
                return results
            for key in pending:
                base = targets[key][0]
                try:
                    (await client.put(base + f"parts/{n}", content=buf)).raise_for_status()
                except httpx.HTTPError as exc:
                    targets.pop(key)
                    results[key] = {
                        "error": failure(exc, "transfer_interrupted"),
                        "job_id": results[key]["job_id"],
                    }
        for key, (base, _) in targets.items():
            job = results[key]["job_id"]
            try:
                answer = await client.post(base + "seal", json={"size": size, "sha256": sha})
                results[key] = {**answer.raise_for_status().json(), "job_id": job}
            except (ValueError, httpx.HTTPError) as exc:
                results[key] = {"error": failure(exc, "outcome_unknown"), "job_id": job}
        return results

    async def transfer(
        self, client: httpx.AsyncClient, job: str, upload: bool, meta: dict[str, Any]
    ) -> dict[str, Any]:
        if upload:
            sent = await self.publish(
                client, {"workspace": {"job_id": job, "state": "receiving"}}, meta
            )
            return sent["workspace"]
        if not re.fullmatch("[A-Za-z0-9_-]{1,128}", job):
            raise ValueError("invalid_job")
        base = f"file-transfers/{job}/"
        manifest = (await client.get(base + "manifest")).raise_for_status().json()
        if manifest.get("direction") != "download":
            raise ValueError("invalid_direction")
        if not manifest.get("ready"):
            return {
                "state": "pending",
                "job_id": job,
                "hint": "稍后用 file_status 传原 job_id 与 workspace_path 继续取回。",
            }
        size, sha = manifest["size"], manifest["sha256"]
        if (
            not isinstance(size, int)
            or not 0 <= size <= LIMIT
            or manifest["part_size"] != PART
            or not isinstance(sha, str)
            or not re.fullmatch(r"[0-9a-f]{64}", sha)
        ):
            raise ValueError("invalid_manifest")
        transfer = uuid.uuid4().hex
        digest = hashlib.sha256()
        await self._call("start", transfer_id=transfer, size=size)
        try:
            for offset in range(0, size, PART):
                block = (
                    (await client.get(base + f"parts/{offset // PART}")).raise_for_status().content
                )
                if len(block) != min(PART, size - offset):
                    raise ValueError("checksum_mismatch")
                digest.update(block)
                await self.write_block(transfer, offset, block)
            if digest.hexdigest() != sha:
                raise ValueError("checksum_mismatch")
            current = (await client.get(base + "manifest")).raise_for_status().json()
            if (
                not current.get("ready")
                or current.get("sha256") != sha
                or current.get("size") != size
            ):
                raise ValueError("grant_revoked")
            await self._call("finish", transfer_id=transfer, sha256=sha)
        except BaseException:
            with suppress(AgentError):
                await self._call("abort", transfer_id=transfer)
            raise
        result = {"state": "saved", "job_id": job, "size": size, "workspace_path": self.path}
        try:
            (await client.post(base + "receipt", json={"sha256": sha})).raise_for_status()
        except httpx.HTTPError as exc:
            result["receipt"] = failure(exc, "outcome_unknown")
        return result
