// 工作台（首页）全局运行看板的文案：账号额度、节点负载、正在执行的任务、工作目录占用。
export const homeZh = {
  hint: '全平台此刻的运转情况：账号额度、节点负载、正在执行的任务和各员工的工作目录。只显示你有权看到的部分。',
  running: '同时在跑', runningHint: '并发上限 {max}', queued: '排队 {n}',
  nodes: '在线节点', nodesHint: '共 {n} 台启用的节点',
  tight: '额度紧张', tightHint: '共 {n} 个账号，{exhausted} 个已用完',
  quota: { title: '账号', sevenDays: '7天', fiveHours: '5小时', state: '状态', empty: '暂无可用账号', sortHint: '组内按紧张程度排序，任一时段用到 80% 即为紧张。' },
  level: { exhausted: '已用完', tight: '紧张', ok: '正常', unknown: '没读到' },
  load: { title: '节点负载', calls: '并发', disk: '磁盘剩余', offline: '离线', draining: '排空中', empty: '没有启用的节点。' },
  tasks: { title: '正在执行', empty: '现在没有在执行的任务。', elapsed: '已运行', queued: '排队中', runningCount: '{n} 运行中', waitingCount: '{n} 后台等待', queuedCount: '{n} 排队', canceling: '取消中', more: '另有 {n} 个，去运行状态页查看' },
  space: { title: '工作目录占用', total: '{n} 位员工共 {size}', empty: '还没有占用数据。', warnings: { over_direct: '超直连上限', over_relay: '超中转上限', near_relay: '接近上限', stale_worktrees: '有闲置 worktree', partial: '没量完' } },
  trend: { peak: '峰值 {day}：{n}' },
}
export const homeEn = {
  hint: 'How the whole platform is running right now: account quotas, node load, running tasks and each employee\'s workspace. Only what you are allowed to see is shown.',
  running: 'Running now', runningHint: 'Concurrency limit {max}', queued: '{n} queued',
  nodes: 'Online nodes', nodesHint: '{n} enabled nodes in total',
  tight: 'Tight quota', tightHint: '{n} accounts in total, {exhausted} exhausted',
  quota: { title: 'Accounts', sevenDays: '7 days', fiveHours: '5 hours', state: 'Status', empty: 'No available accounts', sortHint: 'Accounts are sorted by quota pressure within each group. Usage of 80% or more in either window counts as tight.' },
  level: { exhausted: 'Exhausted', tight: 'Tight', ok: 'OK', unknown: 'Not read' },
  load: { title: 'Node load', calls: 'Concurrency', disk: 'Disk free', offline: 'Offline', draining: 'Draining', empty: 'No enabled nodes.' },
  tasks: { title: 'Running', empty: 'No tasks are running right now.', elapsed: 'Running for', queued: 'Queued', runningCount: '{n} running', waitingCount: '{n} waiting', queuedCount: '{n} queued', canceling: 'Canceling', more: '{n} more on the runtime status page' },
  space: { title: 'Workspace usage', total: '{n} employees, {size} in total', empty: 'No usage data yet.', warnings: { over_direct: 'Over direct limit', over_relay: 'Over relay limit', near_relay: 'Near limit', stale_worktrees: 'Idle worktrees', partial: 'Partly measured' } },
  trend: { peak: 'Peak {day}: {n}' },
}
export const homeJa = {
  hint: 'プラットフォーム全体の現在の稼働状況です。アカウントの利用枠、ノードの負荷、実行中のタスク、各 AI 社員の作業ディレクトリを表示します。閲覧権限のある範囲だけが表示されます。',
  running: '同時実行中', runningHint: '同時実行の上限 {max}', queued: '待機 {n} 件',
  nodes: 'オンラインのノード', nodesHint: '有効なノードは計 {n} 台',
  tight: '利用枠が逼迫', tightHint: 'アカウント計 {n} 件、使い切り {exhausted} 件',
  quota: { title: 'アカウント', sevenDays: '7日間', fiveHours: '5時間', state: '状態', empty: '利用できるアカウントはありません', sortHint: '種類ごとに利用枠の逼迫度順で表示します。いずれかの期間で使用率が 80% 以上になると逼迫とみなします。' },
  level: { exhausted: '使い切り', tight: '逼迫', ok: '正常', unknown: '未取得' },
  load: { title: 'ノードの負荷', calls: '同時実行', disk: 'ディスク残り', offline: 'オフライン', draining: 'ドレイン中', empty: '有効なノードはありません。' },
  tasks: { title: '実行中', empty: '実行中のタスクはありません。', elapsed: '経過', queued: '待機中', runningCount: '実行中 {n}', waitingCount: 'バックグラウンド待機 {n}', queuedCount: '待機 {n}', canceling: 'キャンセル中', more: 'ほか {n} 件は稼働状況ページで確認' },
  space: { title: '作業ディレクトリの使用量', total: 'AI 社員 {n} 件、合計 {size}', empty: '使用量のデータはまだありません。', warnings: { over_direct: '直結の上限超過', over_relay: '中継の上限超過', near_relay: '上限に接近', stale_worktrees: '放置された worktree', partial: '一部のみ計測' } },
  trend: { peak: 'ピーク {day}：{n}' },
}
