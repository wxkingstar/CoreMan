"""合并、发布时带给发布服务的「本人点过同意」：格式和接收端共用一份固定样例。"""

from __future__ import annotations

from coreman.core.work_tasks import ship_proof

KEY = "k" * 32
AGREED = {
    "task": "T-7",
    "at": 1790000000,
    "action": "merge",
    "repo": "company/app",
    "number": 12,
    "head": "abcdef0123456789",
    "base": "main",
}
# 接收端的用例里也有这一串：改了格式，两边要一起改。
SAMPLE = (
    "v1.eyJ0YXNrIjoiVC03IiwiYXQiOjE3OTAwMDAwMDAsImFjdGlvbiI6Im1lcmdlIiwicmVwbyI6ImNvbXBhbnkvYXBw"
    "IiwibnVtYmVyIjoxMiwiaGVhZCI6ImFiY2RlZjAxMjM0NTY3ODkiLCJiYXNlIjoibWFpbiJ9"
    ".e954dc4608d3e2e49ead6d9a615dc076627ccb16c14e85ff8a839bb7b5f123a3"
)


def test_the_format_both_sides_agreed_on():
    assert ship_proof.sign(KEY, "test.payload.signature", AGREED) == SAMPLE


def test_the_proof_only_fits_the_token_it_is_sent_with():
    other = ship_proof.sign(KEY, "test.payload.other", AGREED)
    assert other.rsplit(".", 1)[0] == SAMPLE.rsplit(".", 1)[0] and other != SAMPLE
