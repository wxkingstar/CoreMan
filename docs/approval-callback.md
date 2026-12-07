# 审批结果回调：审批有结果时叫醒任务

AI 员工替人在外部系统提了申请（开权限、发布门禁、变更单这类），这一轮里等不到结果时，用
`wait_for_approval(what, ref)` 登记后结束这一轮。审批系统在平台外面，默认平台只能每 30 分钟叫员工
复查一次。接上这个回调后，申请有结果时审批系统通知平台，等这张申请的任务在下一次巡检（30 秒内）
复查、接着做。

回调只是提醒：批没批由员工复查那一轮实时确认，平台不凭回调替它做事。

## 配置

| 设置项 | 说明 |
|---|---|
| `APPROVAL_CALLBACK_SECRET` | 回调的签名密钥，与审批系统那边配的一致。配了才开接口；不配时接口回 503，平台只靠定时复查。 |

## 接口

`POST <PUBLIC_BASE_URL>/api/integrations/approvals/callback`

请求头：

- `X-Approval-Timestamp`：发出时的 Unix 秒，与平台时间相差不超过 5 分钟。
- `X-Approval-Signature`：`HMAC-SHA256(密钥, 时间戳 + "\n" + 报文原文)` 的十六进制。

报文（JSON）：

```json
{"source": "access-requests", "ref": "321", "status": "approved", "requester": "zhangsan"}
```

| 字段 | 说明 |
|---|---|
| `source` | 哪个审批系统，自己起名，只用来去重和记日志。 |
| `ref` | 申请编号：员工提申请时审批系统返回给它的那个，可带 `#`。 |
| `status` | `approved`、`rejected`、`expired`、`cancelled`；其他值收下不处理。 |
| `requester` | 申请人在平台的登录名或邮箱。`ref` 和它至少给一个。 |

应答：验签失败 401，报文不合规 400，其余 200（重复的回调回 `{"duplicate": true}`）。投递失败时
审批系统可以重试；不重试也行，定时复查会兜住。

## 怎么认出是哪件任务

1. 按申请编号：和员工登记的 `ref` 一样的任务。
2. 没对上时按申请人：他是代表人的、在等审批的任务。
3. 还对不上：所有在等审批的任务都复查一次。多查一轮没有坏处，漏掉的要等到下一次定时复查。

## 冒烟

不带签名的请求应得到 401（没配密钥时是 503）：

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST "$PUBLIC_BASE_URL/api/integrations/approvals/callback" -d '{}'
```
