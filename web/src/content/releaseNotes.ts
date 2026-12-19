// 每日工作流按北京时间从合入 main 的 PR 生成记录，保留手写说明和显式版本号。
import generated from './dailyReleases.json' with { type: 'json' }
// GitHub Release 也从这里生成（web/scripts/github-releases.mjs），改了这里会同步更新。2026-12-16（v1.0.0）起每天是一个补丁版本：
// 不写 version 时自动接着前一天加第三位（v1.0.1、v1.0.2…），过完这一天由每日工作流打标签、发镜像；要跳到 v1.1.0 等就在那天写明 version。

export type ChangeType = 'new' | 'improved' | 'fixed'
export type ChangeArea = 'feishu' | 'wecom' | 'runtime' | 'skills' | 'systems' | 'assistant' | 'tasks' | 'console' | 'platform'

export interface ChangeItem {
  type: ChangeType
  area: ChangeArea
  text: string
  prs?: number[]
}

export interface ReleaseDay {
  date: string
  /** 当天打的版本标签 */
  version?: string
  /** 当天的主题，一句话 */
  title: string
  items: ChangeItem[]
}

/** 从这一天起每天是一个补丁版本 */
export const VERSIONED_FROM = '2026-12-16'

const SEMVER = /^v(\d+)\.(\d+)\.(\d+)$/

function compareVersions(a: string, b: string): number {
  const x = SEMVER.exec(a)!.slice(1).map(Number)
  const y = SEMVER.exec(b)!.slice(1).map(Number)
  for (let i = 0; i < 3; i++) if (x[i] !== y[i]) return x[i]! - y[i]!
  return 0
}

/** VERSIONED_FROM 起每一天的版本号（date → vX.Y.Z）：写了 version 的用它，没写的接着前一天加第三位 */
export function versionsOf(days: ReleaseDay[]): Map<string, string> {
  const versions = new Map<string, string>()
  let last: string | null = null
  for (const day of days.filter(day => day.date >= VERSIONED_FROM).sort((a, b) => a.date.localeCompare(b.date))) {
    let version = day.version
    if (!version) {
      if (!last) throw new Error(`${day.date}：${VERSIONED_FROM} 起的第一天要写明 version`)
      const parts: string[] = SEMVER.exec(last)!.slice(1)
      version = `v${parts[0]}.${parts[1]}.${Number(parts[2]) + 1}`
    }
    if (!SEMVER.test(version)) throw new Error(`${day.date}：版本号 ${version} 不是 vX.Y.Z`)
    if (last && compareVersions(version, last) <= 0) throw new Error(`${day.date}：版本号 ${version} 没有比前一天的 ${last} 大`)
    versions.set(day.date, version)
    last = version
  }
  return versions
}

export const MANUAL_NOTES: ReleaseDay[] = [
  {
    date: '2026-12-19',
    title: 'API 设置页可对照六种任务模式，员工排行按 Token 用量排序',
    items: [
      { type: 'improved', area: 'systems', text: 'API 设置页和对接文档列出六种任务模式，可以对照群聊和私聊中沿用哪些上下文、谁能看到回复、写操作何时需要确认。', prs: [772, 773] },
      { type: 'improved', area: 'console', text: 'AI 员工排行显示 Token 用量合计，按用量从高到低列出前 50 名。', prs: [774] },
      { type: 'fixed', area: 'feishu', text: '采纳推荐方案后，卡片上的操作区立即置灰并移除按钮，避免重复提交。', prs: [771] },
    ],
  },
  {
    date: '2026-12-18',
    title: '飞书任务群减少重复提醒，业务系统标明仿真环境的数据影响',
    items: [
      { type: 'new', area: 'systems', text: '业务系统区分线上、仿真和测试环境。选择仿真环境时会提示操作会影响线上数据。', prs: [767] },
      { type: 'improved', area: 'console', text: '账号额度条用细线标出当前周期已经过去的时间，悬停可查看详情，方便对比用量和时间进度。', prs: [765, 766] },
      { type: 'improved', area: 'tasks', text: '任务卡住时，决策卡列出可选方案，方便直接选择下一步。', prs: [768] },
      { type: 'fixed', area: 'feishu', text: '群回复里的文字 @ 会按群成员匹配并合并提醒。只读排查交接后只回复一次，避免重复提醒提问人。', prs: [764, 769] },
      { type: 'fixed', area: 'tasks', text: '子任务有结果后，即使调度员已结束等待，也会收到结果并继续处理。', prs: [763] },
      { type: 'fixed', area: 'tasks', text: '发布前核对实际上线版本，避免把手动触发工作流时的提交误认为已上线的版本。', prs: [768, 770] },
    ],
  },
  {
    date: '2026-12-17',
    title: '个人助理默认按需响应，工作台按账号展示剩余额度',
    items: [
      { type: 'new', area: 'assistant', text: '个人助理默认不主动盯消息，仍可随时交办任务。本人可开启「盯消息」，紧急待跟进事项通过飞书卡片提醒，办结后卡片显示处理结果。', prs: [755, 756] },
      { type: 'new', area: 'assistant', text: '管理员可统一配置助理能访问的域名、技能和 MCP 服务，预设技能环境。个人身份的 MCP 写操作逐次通过 Tower 审批。', prs: [748, 750, 753] },
      { type: 'new', area: 'console', text: '工作台按 Claude、GPT、Antigravity 和 OpenCode 分区展示账号的 7 天和 5 小时额度，排除私有运行时账号。', prs: [751, 754] },
      { type: 'new', area: 'systems', text: '自 v1.0.0 发布后，个人凭证表单可以直接向业务系统投递密钥，浏览器获取的密钥也可在本人确认后直接投递。', prs: [730, 733] },
      { type: 'improved', area: 'tasks', text: '问题卡完整显示背景，报告中的待定问题逐条列出，代选的答案可以逐条修改。任务群里向实际报告问题的人确认，只读排查不再弹确认卡。', prs: [746, 760, 762] },
      { type: 'improved', area: 'console', text: '首页额度表适配手机屏幕，「我的助理」概览卡片支持窄屏和深色模式。', prs: [729, 759] },
      { type: 'fixed', area: 'runtime', text: '添加席位后立即显示登录和上报进度，修复 OpenCode 已登录仍显示待登录的问题。普通员工切换运行时时不再列出助理专用节点。', prs: [749, 757, 758] },
      { type: 'fixed', area: 'runtime', text: '数据库短暂不可用时，进行中的对话可以继续。手动停止的任务不再误报超时。', prs: [736, 743] },
    ],
  },
  {
    date: '2026-12-16',
    version: 'v1.0.0',
    title: '正式版 1.0.0，之后每天发一个补丁版本',
    items: [
      { type: 'new', area: 'platform', text: '发布 1.0.0：0.2.0 以来的全部功能和修复见 CHANGELOG。从这一天起每天发一个补丁版本（1.0.1、1.0.2…），每个版本都有镜像、运行时安装包和快速体验用的 compose.yaml，GitHub Releases 的 Latest 始终是最新版本，README 快速体验的下载链接恢复可用。' },
    ],
  },
  {
    date: '2026-12-15',
    title: '出错时说清楚怎么办，个人助理可以先不授权消息',
    items: [
      { type: 'new', area: 'assistant', text: '个人助理开通时可以选「不授权消息」：飞书授权页不申请任何消息权限，平台也不读消息，日程、邮件、文档、审批照常可用；之后本人随时可以在「授权范围」卡片或「我的助理」页开启消息，开启后补问口吻样本、重点群和工作时段。', prs: [709] },
      { type: 'fixed', area: 'assistant', text: '个人助理的私聊里，不是所有者本人发来的消息不再开轮回复。', prs: [726] },
      { type: 'improved', area: 'tasks', text: '私聊里建、派给 AI 员工的任务，点「确认并开工」就直接开工，不再停在待开工；调度员私聊里一位员工能做完的事，卡上可以选「确认并开工」或「建群开工」。', prs: [700] },
      { type: 'fixed', area: 'tasks', text: '人在问题卡上同意或叫开工后，任务回合里的业务系统写操作会发确认卡给以其身份做事的人（任务群里发群、否则发私聊），点了就执行，不用再去私聊重说一遍。', prs: [715] },
      { type: 'improved', area: 'feishu', text: '私聊和群里 @ 的消息排上队就打「处理中」表情，AI 员工正忙时也看得出消息收到了。', prs: [701] },
      { type: 'fixed', area: 'feishu', text: '群里先发附件、再单独 @ AI 员工时，刚发的图片和文件会一起带进这一轮。', prs: [723] },
      { type: 'improved', area: 'feishu', text: '出错时的回复改成能照做的说明：节点离线、正在维护、没配运行时各说各的；平台处理出错（开始回复前后都算）会告诉你可以重试并附任务编号；排队等确认的消息到期作废时也会说一声。', prs: [688, 706, 708] },
      { type: 'improved', area: 'feishu', text: '额度用完时不再贴运行时的英文原话和整张额度表，改成一句「什么时候恢复、现在可以怎么办」；额度表和切换卡只给能切换运行时的人。', prs: [721] },
      { type: 'improved', area: 'feishu', text: '一轮被中断后的收尾说明统一成一种说法：有过输出的回复「继续」接着做，一点输出都没有的请重发；硬超时也补上了说明。', prs: [720] },
      { type: 'fixed', area: 'feishu', text: '群里发「停止」只停发话人自己交代的任务，和卡片上的停止按钮一致；别人点了不属于他的卡片，提示如实说只有提问人可以选。', prs: [705, 696] },
      { type: 'improved', area: 'console', text: '普通成员点开群聊回复里的「会话记录」链接时，看到的是为什么看不了的说明，不再只是一句没有权限。', prs: [697] },
      { type: 'improved', area: 'console', text: '对话记录按关键词搜索、没选时间范围时默认只查最近 30 天，页面上写明并可一键搜索全部时间；命令行加 --all-time。', prs: [699] },
      { type: 'improved', area: 'console', text: '删除确认写明删的是哪一个和后果；停用 AI 员工、取消定时任务的本次执行先确认，取消和禁用成功后有提示。', prs: [710] },
      { type: 'fixed', area: 'console', text: '任务页的评论、指派、交付、取消、重开和成员编辑提交失败时，写好的内容都保留，评论不会重复发出。', prs: [689, 703] },
      { type: 'fixed', area: 'console', text: '接口失败不再显示成「没有数据」或把人踢回登录页；断网、超时、网关出错时按界面语言说明，不再显示英文报错。', prs: [695, 702] },
      { type: 'improved', area: 'console', text: '界面语言第一次打开时跟随浏览器，日文词条补齐。', prs: [704] },
      { type: 'improved', area: 'console', text: 'AI 员工、定时任务、成员等七张宽表的操作列固定在右侧；员工详情页签写进地址，刷新和转发都停在同一页签；侧栏「任务」显示待我处理的数量。', prs: [707, 712] },
      { type: 'new', area: 'systems', text: '业务系统经 API 调 AI 员工时，群承接模式也能静默执行，还可以让任务在自己的新会话里跑，不挤在群主会话里排队。', prs: [690] },
      { type: 'fixed', area: 'skills', text: '告警排查和讨论汇总回合不再挂账号池授权的 MCP 技能；没人点名的旁听、调度回合不能经云签名代理做写操作。', prs: [724, 725] },
      { type: 'improved', area: 'runtime', text: '节点上报的版本带上源码提交号，节点列表里能看出哪台漏升；守护进程恢复支持 Python 3.10。', prs: [718, 686] },
      { type: 'fixed', area: 'platform', text: '更稳：调度器某一项出错不再挡住同一轮后面的项；任务心跳合成一条语句、连接池按并发数定，不再把健康任务误判失联；开轮持锁期间不再等外部请求；后台循环意外退出时 /health 返回 503。', prs: [687, 692, 713, 722, 716] },
      { type: 'improved', area: 'platform', text: '日志好查了：消息入队、任务处理、API 请求的日志带上能互相对上的标识，兜底的异常日志带调用栈（仍不带异常消息）。', prs: [719, 714] },
      { type: 'fixed', area: 'platform', text: '部署脚本 deploy/coreman 能转发管理命令行的全部命令组，不认识的命令明确报未知。', prs: [694] },
    ],
  },
  {
    date: '2026-12-14',
    title: '工作台改成全局运行看板，合并转发里的附件也能读',
    items: [
      { type: 'new', area: 'console', text: '工作台改为全局运行看板：同时在跑、在线节点、额度紧张、成本四张卡，加每日使用趋势、运行时额度、节点负载、正在执行和工作目录占用；额度表只列用得了的运行时，去掉了「常用入口」。', prs: [678, 680, 683, 684] },
      { type: 'improved', area: 'console', text: '工作目录占用和旧副本清理确认开放给 AI 委员会。', prs: [682] },
      { type: 'fixed', area: 'feishu', text: '合并转发里的图片、PDF 会一并下载交给 AI 员工；私聊里单独转来的合并转发不再被静默丢弃。', prs: [679, 681] },
      { type: 'new', area: 'feishu', text: '用个人授权时也能读多维表格仪表盘。', prs: [572] },
      { type: 'new', area: 'systems', text: '业务系统经 API 调 AI 员工的群承接任务，可以指定回复群里的某条消息（如告警），回复挂在它下面。', prs: [685] },
      { type: 'improved', area: 'runtime', text: '节点自动清理收走已关闭满 3 天的任务目录，以及失效的子代理 worktree、分支改过名的已合并 worktree 等残留；没推送的内容先挪进过期区保留 30 天。', prs: [675, 676] },
    ],
  },
  {
    date: '2026-12-13',
    title: '工作台和项目首页能看 CoreMan 介绍短片',
    items: [
      { type: 'new', area: 'console', text: '工作台快捷入口下方新增两支 CoreMan 介绍短片（可开中文字幕），点开才加载，关掉即停；GitHub 项目首页的中英文 README 也能直接看。', prs: [672] },
      { type: 'improved', area: 'runtime', text: '系统提示词写明节点的 Docker 是共用的：不另起守护进程、不改网络，节点出问题时停下来告诉用户。', prs: [673] },
    ],
  },
  {
    date: '2026-12-12',
    title: '计算分配按剩余额度安排员工，工作目录有了完整的清理和占用视图',
    items: [
      { type: 'new', area: 'console', text: '运行时页新增「计算分配」（平台管理员与 AI 委员会可用）：按各账号 7 天剩余额度、整周负载和最忙的 5 小时，提出每位员工该在哪个运行时，预览写明从哪到哪、模型怎么变、为什么；勾选后一键排切换，命令行是 coreman runtimes rebalance。账号会超时先挪一个就够的最小员工，同一种 AI 优先，尽量不换 AI。', prs: [655, 658, 663, 670] },
      { type: 'new', area: 'runtime', text: '员工可以固定模型：平台替它换运行时（自动切换、调度员代换、迁出节点、计算分配）时，只换到提供同一模型的同种 AI；管理台手动切换不受限。', prs: [655] },
      { type: 'improved', area: 'runtime', text: '额度用完时的自动切换按各账号已用加已预留给别人的额度分散员工，不再把人分到快用完的账号上、过一会儿又得再换。', prs: [663] },
      { type: 'new', area: 'runtime', text: '节点定期清理员工工作目录：闲置的依赖和构建缓存、已推送的临时克隆、临时虚拟环境、tmp/ 下过期的文件按期限清掉；节点的 Go 构建缓存有了上限。员工的系统提示词里写明了这些规则。', prs: [654, 665] },
      { type: 'new', area: 'runtime', text: '旧交付物（outputs/、deliverables/、jobs/ 下 7 天没动的）转存到对象存储保留 30 天，原处留下载链接和取回命令；工作目录抽屉加「已转存」页签。', prs: [656] },
      { type: 'new', area: 'runtime', text: '换走之后留在原节点的旧副本 7 天后瘦身、30 天后删除；节点每 6 小时上报工作目录占用，员工的工作目录抽屉和运行时页能看到大在哪里、换运行时换不换得动，超限会提醒。', prs: [665, 667, 669] },
      { type: 'fixed', area: 'runtime', text: '换运行时该带的带走、不该带的留下：开发模式 worktree 里没提交的改动跟着走，员工自己建的 .coreman- 开头文件和目录内的链接也带走；非标准名的虚拟环境和被忽略的构建缓存不再搬。', prs: [650, 662] },
      { type: 'fixed', area: 'runtime', text: '原运行时离线时，「使用已有目录」也能把员工换走。', prs: [652, 657] },
      { type: 'improved', area: 'runtime', text: '系统提示词新增「节点已装的先用」：先用节点上的 Python 包和命令行工具，缺包时建继承式虚拟环境只装缺的那个，不再各自从零装一份。', prs: [666] },
      { type: 'new', area: 'runtime', text: '模型目录内置 GPT-6.3 Astra 的价格和思考档位，可以用「换新版本」替换 GPT-6.2 Astra（节点需要 Codex CLI 0.177.1）。', prs: [668] },
      { type: 'new', area: 'console', text: '运行时页标签栏右侧显示账号统计和每月费用估算，只数在线节点上登录有效的账号，同一账号只算一次。', prs: [659, 660, 661, 664] },
      { type: 'fixed', area: 'tasks', text: '等审批的复查不再刷屏：还没批时什么都不发，批了或被拒后才补一句进展；别的申请批了不再叫醒这件任务。', prs: [653] },
      { type: 'fixed', area: 'tasks', text: '任务群解散确认卡点了没反应的问题修好了，不是提出人或代表人点的会在卡上写明谁能确认；调度员建的任务群里进展卡自动置顶。', prs: [671] },
      { type: 'improved', area: 'tasks', text: '开发环境预览的前端改用监听模式的生产构建，远程打开不再长时间白屏。', prs: [671] },
    ],
  },
  {
    date: '2026-12-11',
    title: '发布卡列出一起上线的 PR，OAuth MCP 技能有了账号池',
    items: [
      { type: 'new', area: 'tasks', text: '发布卡上列出这次会一起上线的 PR（编号、标题、合并人），回滚时写明会撤下哪些，版本和线上一样时直接说明。', prs: [643] },
      { type: 'new', area: 'skills', text: '需要 OAuth 的远程 MCP 技能（如 Figma）可以开账号池：平台统一授权，多个账号按当天调用量轮换，被限流自动冷却换号；开了账号池的技能能设为全局，换节点、换 AI 都不用重新授权。', prs: [645] },
      { type: 'new', area: 'console', text: '运行时页的绑定员工数可以点开，列出这些员工最近 1 / 7 / 30 天在这个运行时上的对话数和 Token 用量，带合计和柱状条；命令行是 coreman runtimes bot-usage。', prs: [648, 649, 651] },
      { type: 'fixed', area: 'tasks', text: '子任务、静默执行等不在群里的任务回合，也能以本人身份建飞书文档了（需要升级运行时节点）。', prs: [646] },
      { type: 'improved', area: 'runtime', text: '节点定期清理也覆盖换走员工的旧目录：闲置 worktree 里的依赖删掉，换机同步留下的、没有 .git 的残留目录也清掉。', prs: [644, 647] },
    ],
  },
  {
    date: '2026-12-10',
    title: '交付后的安排按类型分流，待定问题逐条在线作答',
    items: [
      { type: 'new', area: 'tasks', text: '交付后的安排按类型分流，取代没人勾的「还要人处理」清单：验收问写明的那个人，3 天没回自动通过；要拍板的交回员工去问；待办建成派给这个人的任务、进「待我处理」；给 AI 的建成任务等人叫开工；只需知会的在群里 @ 他。', prs: [635] },
      { type: 'new', area: 'tasks', text: '一次要定好几件事时可以逐条作答：飞书卡片里每条一个下拉（默认选推荐）加备注，任务页每条一排选项；没动的按推荐，结果逐条交回提问的员工。', prs: [641] },
      { type: 'improved', area: 'console', text: '新建 AI 员工只需填名称：标识按拼音自动生成，运行时自动挑一台在线、健康、额度充足的。', prs: [638] },
      { type: 'new', area: 'console', text: '运行时管理页新增「个人助理运行时」标签页，只给个人助理用的节点不再混在运行时列表里；节点地址只显示 IPv4。', prs: [637, 636] },
      { type: 'fixed', area: 'tasks', text: '刚在群里回答完不再被催；催办 @ 卡上问的那位，他不在群里时先拉进群。', prs: [640, 642] },
      { type: 'fixed', area: 'tasks', text: '「以你的身份操作飞书文档」授权卡点「同意」没反应的问题修好了。', prs: [640] },
    ],
  },
  {
    date: '2026-12-09',
    title: '合并上线按仓库放行，任务里能以本人身份建飞书文档',
    items: [
      { type: 'new', area: 'tasks', text: '合并、上线按仓库放行：每个仓库登记类型（面向外部用户 / 内部系统）和放行人名单，合并卡、发布卡由平台按登记问人，名单里任何一位点同意就以他的身份合并、发布；没登记的仓库可以设一位默认放行人。管理台新增「仓库放行」页，命令行新增 repo-gates。', prs: [614, 617] },
      { type: 'improved', area: 'tasks', text: '合并之前需求负责人和技术负责人都能拍板：讨论汇总的确认卡改发给需求负责人，合并前的问题和验收两位谁答都算；纯技术改动、没有东西可看的，调度员写明理由就能免验收。', prs: [614, 617] },
      { type: 'improved', area: 'tasks', text: '发合并卡、发布卡之前先核对 GitHub：PR 已经合并、要发的环境已经包含这次改动的，不再问人，直接进入下一步。', prs: [618] },
      { type: 'new', area: 'tasks', text: '任务里需要以本人身份新建飞书文档或表格时，员工发一张卡片 @ 本人写明用途；本人点一次同意（还没授权时顺带完成授权），这件事做完之前都有效。不同意或 24 小时没人点时，员工改用别的办法。', prs: [619] },
      { type: 'new', area: 'console', text: '运行时页新增「按底座」视图：按 Claude、Codex 等底座看正常账号、所在节点、绑定员工和平均用量；节点表每行压到两行，额度条悬停显示重置倒计时和重置时刻。', prs: [620] },
      { type: 'improved', area: 'tasks', text: '任务页「现在要你定」卡片显示完整背景：按原来的分行分段，小标题加粗，网址可以点。', prs: [613] },
      { type: 'fixed', area: 'tasks', text: 'AI 员工停下等人回答时，巡检不再反复叫醒牵头的调度员；额度用完后的等待也不再算作新进展。', prs: [616] },
      { type: 'improved', area: 'tasks', text: '架构现状复核只给讲本员工系统架构的说法标「（待确认）」，业务规则、操作细节和别的员工系统的说法不再标；规则改版后，复核过的员工按新规则重做一次。', prs: [615] },
      { type: 'fixed', area: 'tasks', text: '以本人身份建飞书文档的授权卡：员工不在任务群里时改为私信本人，不再发不出去白等 24 小时；等本人点卡期间巡检不再叫醒调度员。', prs: [621] },
      { type: 'new', area: 'runtime', text: '席位可以暂停服务：当前席位暂停后，员工经自动切换换到本机别的席位或别的运行时，手上这一轮做完才搬。', prs: [626] },
      { type: 'new', area: 'runtime', text: '支持 OpenCode 2.x（同时兼容 1.x，节点可以先升级再换 CLI），运行时页显示 OpenCode Go 的 5 小时和每周额度。', prs: [634] },
      { type: 'improved', area: 'runtime', text: '开发模式 worktree 清得更及时：已合并的（含 squash 合并、远端分支已删）闲置 24 小时就删，闲置的 worktree 删掉依赖和构建产物；换运行时不再搬这些能重建的内容。', prs: [624] },
      { type: 'fixed', area: 'runtime', text: '只报 7 天窗口的账号（如 Codex）额度恢复后及时清掉「已用完」标记，自动切换能重新用上它。', prs: [633] },
      { type: 'improved', area: 'systems', text: '写操作确认卡改成人能看懂的样子：一句话标题，按字段列原值和新值，字段名用业务系统接口里的说明，AI 写的影响说明放进正文；只改 1 项不再套批量卡片。', prs: [628] },
      { type: 'fixed', area: 'systems', text: '批量结果卡：业务系统按规则拒绝的项不再给重试按钮，失败原因完整显示；重试后标出第几次，没有变化时不再续接对话刷屏。', prs: [627] },
      { type: 'improved', area: 'console', text: '运行时页每行的操作收进「更多」菜单，宽屏下表格不再横向滚动，节点按名称排序；切换运行时弹框更紧凑、可按类型筛选；员工列表的类型标签按各家 logo 配色。', prs: [623, 625, 629, 631] },
      { type: 'new', area: 'console', text: '自动切换记录页列出还在排队、正在切换的切换。', prs: [630] },
    ],
  },
  {
    date: '2026-12-08',
    title: '旁听的调度员被 @ 照常安排，Cmd+K 直达任务，飞书视频能收了',
    items: [
      { type: 'new', area: 'console', text: '任何页面按 Cmd+K（Windows 为 Ctrl+K）打开任务跳转框，输入任务号、数字或任务链接回车直达，先显示任务号和标题再打开；任务不存在或看不到时留在框里提示。管理台顶栏也加了入口。', prs: [601, 603, 611] },
      { type: 'improved', area: 'tasks', text: '旁听档的调度员平时只听不说，被 @ 时在任何群都照常分派、回话，并把上次处理之后群里说的话一并处理（最多往回 3 天、100 条）；只有一位同事的群里不用 @ 也照常安排。', prs: [604, 607, 608] },
      { type: 'improved', area: 'tasks', text: '调度员牵头的任务群里，没 @ 它的话照样补充进任务，但不在群里回话；有人在等的进展另发一条消息 @ 他，不再只是原地更新进展卡。', prs: [605] },
      { type: 'new', area: 'tasks', text: '在群里告诉调度员任务办完后留下的某件事已经办了、不用办了或只办了一部分，调度员会在任务页和进展卡上勾掉或改写那一条。', prs: [606] },
      { type: 'improved', area: 'tasks', text: '等外部审批时，员工登记在等哪张申请，平台每 30 分钟叫它实时查一次，审批系统有结果时也能回调立即叫醒；有人问进展时先查一次再回答，不再复述几小时前的状态。', prs: [600] },
      { type: 'new', area: 'feishu', text: '飞书视频消息按文件附件收下：私聊直接交给员工，群里随任务附件一起收，并提示员工先抽帧成图片再看（节点上需要有 ffmpeg）。', prs: [612] },
      { type: 'fixed', area: 'feishu', text: '卡片里时间线某一步写得太长时按有序列表显示，不再贴出一段 JSON。', prs: [609] },
      { type: 'improved', area: 'console', text: '新建、编辑员工时，运行时下拉和切换弹框一样，只列出能承接员工的运行时。', prs: [598] },
      { type: 'fixed', area: 'runtime', text: '开发模式下别的会话占着同一个分支时，原会话不再每轮都报「运行节点连接中断」并反复重试；建不出工作目录时提示里写明原因。', prs: [599] },
    ],
  },
  {
    date: '2026-12-07',
    title: '新建的飞书员工默认旁听群聊，待回答的事不再限 5 件',
    items: [
      { type: 'improved', area: 'feishu', text: '配了判断服务时，新建的飞书员工默认旁听群聊（只判断、记录，不发言），扫码建应用时一并申请读群消息的权限；「试运行」改名为「旁听」，旁听职责说明可以不填。', prs: [589] },
      { type: 'improved', area: 'tasks', text: '去掉「每人同时最多 5 件待回答的事」的上限：一位同事手上的事多时，验收、提问照常发得出去，不再被拒绝。', prs: [594] },
      { type: 'improved', area: 'tasks', text: '员工的架构现状文档有变化后，调度员知识库会对照全文复核这位员工负责的系统页：矛盾的说法按文档改写，文档没写到的标「（待确认）」。', prs: [593] },
      { type: 'improved', area: 'console', text: '切换运行时弹框只列出能承接员工的运行时：登录失效、状态未知、未启用、节点离线等用不了的不再出现。', prs: [595] },
      { type: 'improved', area: 'tasks', text: '少找人确认：需求负责人在任务群里说的话直接交给调度员、以他本人的身份推进，不再出确认卡；验收卡先写这次改了什么、逐个场景给直达链接，同一版本只发一张；验收后有新提交，直接请需求方只复看相关的几条。', prs: [596] },
    ],
  },
  {
    date: '2026-12-06',
    title: '截止提醒卡片写明为什么找你、该怎么办',
    items: [
      { type: 'improved', area: 'tasks', text: '截止提醒卡片重做：写明还剩多久、为什么找你、现在卡在谁手上、怎么办，主按钮是「去处理」或「看进展」，超期的标红；时间按看的人的时区显示。', prs: [592] },
      { type: 'improved', area: 'tasks', text: 'AI 员工正常在做的事、建好时离截止就不到一天的事，不再发「快到期」提醒。', prs: [592] },
      { type: 'improved', area: 'tasks', text: '调度员知识库的运行记录带上各阶段耗时，看得出时间花在读材料、抽取还是编译。', prs: [591] },
    ],
  },
  {
    date: '2026-12-05',
    title: '调度员可以替人切换运行时，长任务详情打开更快',
    items: [
      { type: 'new', area: 'runtime', text: '在群里或私聊里让调度员切换 AI 员工的运行时：按发话人本人的权限出确认卡，可以去掉个别员工，确认后逐个切换并把结果写回卡片。', prs: [587] },
      { type: 'new', area: 'tasks', text: 'AI 员工在工作目录里维护的「架构现状」文档随规则备份一起保存，调度员知识库以它作为系统现状的依据。', prs: [590] },
      { type: 'improved', area: 'console', text: '任务详情首屏只取最近 100 条经过，更早的在底部「加载更早的经过」里分页取，长任务打开更快。', prs: [584] },
      { type: 'improved', area: 'tasks', text: '调度员知识库编译不再让模型写编译日志，每轮并入的条数从 40 加到 60，用的额度更少。', prs: [586] },
      { type: 'fixed', area: 'tasks', text: '调度员知识库清除时不再把编译日志和批次范围当成没清干净，不会每天反复重跑清除。', prs: [585] },
    ],
  },
  {
    date: '2026-12-04',
    title: '开发任务推进提速：点同意就由平台合并发布，GitHub 事件直接叫醒任务',
    items: [
      { type: 'new', area: 'tasks', text: '合并卡、发布卡点同意后，由平台以点的人的身份直接合并、发布，不用再另派 AI 员工去做；没接发布服务的仓库，改派员工用点同意的人自己的 GitHub token 去做。', prs: [564, 577] },
      { type: 'new', area: 'tasks', text: '接入 GitHub webhook：CI 结果、合并、冲突、批准、发布结果直接叫醒任务，员工不用在一轮里守着 CI。', prs: [566] },
      { type: 'improved', area: 'tasks', text: '任务因外部原因停下后会自动叫醒：额度恢复、连接出错或到了单轮时限、节点恢复、凭证存好之后接着做；调度员等子任务时也能被评论叫醒，还能约好到点叫醒。', prs: [562, 565] },
      { type: 'new', area: 'tasks', text: '开发类任务合并前加「需求方验收」：评审通过后由需求负责人在分支环境验收；验收绑定当时的提交，之后有新提交要重新验收。', prs: [570, 573] },
      { type: 'new', area: 'tasks', text: '开发类任务加轻量通道：改动不超过 20 行、3 个文件，且不碰迁移、依赖、CI、鉴权等的小改，技术负责人看过 diff 卡点一下就合并。', prs: [575] },
      { type: 'improved', area: 'tasks', text: '开发流程少走弯路：全量测试只跑一次，改动前就失败的检查不挡合并，默认分支随时可发；合并卡和批准发布不再占问人次数，代表人换了之后排队中的补充也不丢。', prs: [563, 567] },
      { type: 'fixed', area: 'tasks', text: '父任务完成或取消时，下面没结束的子任务一起取消，正在执行的先停下，不再接着催办。', prs: [576] },
      { type: 'improved', area: 'feishu', text: '飞书网关重启或发布时先连新的再断旧的，交接期间的消息不再晚到几分钟、也不再被回复两次。', prs: [574] },
      { type: 'fixed', area: 'feishu', text: '「飞书应用缺少权限」卡片只推给机器人创建者，不再推给补不了权限的协作者。', prs: [561] },
      { type: 'improved', area: 'runtime', text: '运行时节点上报发布包的源码摘要和已装的命令，能看出节点是不是最新包。', prs: [569] },
      { type: 'improved', area: 'console', text: '管理台打开更快：页面资源和接口响应开启压缩、静态资源长期缓存；任务详情刷新只取新增的经过、不再叠发请求；附件缩略图滚到附近才取，并由对象存储缩成小图。', prs: [579, 580, 581, 582, 583] },
      { type: 'fixed', area: 'console', text: '手机端导航和电脑端样式一致；任务进度条步数多时不再压住右边的计数。', prs: [578] },
    ],
  },
  {
    date: '2026-12-03',
    title: '开发类任务先评审再合并，任务附件可以直接预览',
    items: [
      { type: 'new', area: 'tasks', text: '开发类任务改为先评审、再合并、合并后再验：评审员拉提交、做代码评审、起预览、跑端到端，出绑定提交号的报告；合并卡多一个「看评审报告」按钮。', prs: [548] },
      { type: 'improved', area: 'tasks', text: '牵头的事不白停：等人时先推进不依赖它的步骤，文案、命名这类小事先按推荐做；交回了 PR 的事继续推到上线；子任务卡住或有结果时叫醒调度员。', prs: [551] },
      { type: 'improved', area: 'tasks', text: '只差有人在审批系统里点确认时，不再报卡住、不再把人拉进任务群。', prs: [556] },
      { type: 'fixed', area: 'tasks', text: '群里没 @ 不再派活；点「暂停」或说「终止」后，员工、催问和卡片都真正停下。', prs: [555] },
      { type: 'fixed', area: 'tasks', text: '飞书自己标的「已更新」和只补了 @ 的消息，不再被当成改过的需求。', prs: [550] },
      { type: 'improved', area: 'tasks', text: '任务群名改成「阶段｜T-12 标题」，群名被截断时也看得到编号；群公告可以统一追加一段平台说明。', prs: [557] },
      { type: 'new', area: 'runtime', text: '「额度用完时自动换运行时」新增「只换同模型」一档，适合必须用指定模型的员工。', prs: [552] },
      { type: 'improved', area: 'runtime', text: '多仓库的工作目录也能用开发模式；开发阶段推草稿不再跑完整检查和测试环境。', prs: [554] },
      { type: 'fixed', area: 'runtime', text: '认出「5-hour limit」这类带连字符的额度提示，额度用完时会说明，不再没有回应。', prs: [558] },
      { type: 'new', area: 'feishu', text: '群里发多维表格仪表盘链接，AI 员工能读出上面的图表和数据。', prs: [549] },
      { type: 'fixed', area: 'feishu', text: '开发模式员工回复里附的文件不再「发送失败」：改从会话的工作目录、按这一轮读写过的文件去找。', prs: [542, 545, 547] },
      { type: 'improved', area: 'console', text: '任务附件改成多列小卡片，图片直接显示缩略图，图片、PDF、文本和音视频可以在页面上全屏预览。', prs: [543, 553, 559] },
      { type: 'improved', area: 'console', text: '任务「经过」整体倒序、最新的排最上；环境词单独高亮、事件标签分色，提到的同事显示真实头像。', prs: [544, 546] },
      { type: 'improved', area: 'console', text: '只剩统一登录时，打开登录页直接跳转 SSO。', prs: [541] },
    ],
  },
  {
    date: '2026-12-02',
    title: '任务群更好用：文件挂到任务上，讨论汇总确认，合并前要人审',
    items: [
      { type: 'new', area: 'tasks', text: '任务附件：群里发的文件自动挂到任务上，AI 员工随时可以再取；任务页可以拖拽一次上传多个文件，也能删除。', prs: [521, 532, 534] },
      { type: 'improved', area: 'tasks', text: '核心问题没答案不算完成，事情停在等谁补充；群里看得到停在哪，问进展时有清单。', prs: [522] },
      { type: 'new', area: 'tasks', text: '「等你处理」消息流卡片点开定位到群里的进展卡，点开即删、处理完自动删；任务群每天发一次进展；群菜单直达任务页，进展卡上可以暂停或继续推进，问题卡多一个「该问别人」。', prs: [512, 513, 526] },
      { type: 'new', area: 'tasks', text: '开发任务：平台盯着 PR，合并了自动记「已合并」；合并 PR 前要人审，卡上给出 PR 链接和分支测试环境。', prs: [514, 525] },
      { type: 'new', area: 'tasks', text: '任务群里的讨论由调度员汇总、技术负责人确认后再推进；开发类任务群固定以技术负责人的身份做事，别人插话不换人；群里不再露出调度员的工具调用。', prs: [527, 537] },
      { type: 'improved', area: 'tasks', text: '任务依据的群消息撤回了就暂停并复盘，改过了就以新版为准。', prs: [524] },
      { type: 'improved', area: 'tasks', text: '任务群里的话直接交给牵头的调度员；巡检间隔从 10 分钟起逐次加长、有进展回到 10 分钟；群公告写明需求负责人和技术负责人，调度员按群公告办事，群名带阶段标记。', prs: [510, 511] },
      { type: 'fixed', area: 'tasks', text: '代答写明谁代谁答；换负责人时开着的子任务跟着换；成员接手的任务显示为等人处理而不是进行中；问题卡选项并排、输入框配「提交」。', prs: [530, 533, 536] },
      { type: 'fixed', area: 'tasks', text: '群里接着任务说话时，员工能读到群里发的文件。', prs: [520] },
      { type: 'improved', area: 'runtime', text: '后台等结果不再算卡住；一轮长时间毫无动静满 40 分钟自动停止并说明；子任务回合也走后台阶段，Codex 与 Antigravity 的后台命令不再悄悄丢失或被误判卡住。', prs: [528, 531, 535] },
      { type: 'improved', area: 'platform', text: '点回复卡片的按钮、提交表单算提问人本人的话，写操作不用再让人重打一遍；定时任务可以设时区，没跑完的会标出来。', prs: [497] },
      { type: 'new', area: 'platform', text: '可以关掉飞书、企业微信登录；只剩统一登录时登录页改为单张卡片。', prs: [517] },
      { type: 'improved', area: 'platform', text: 'AI 委员会可以管理更多设置和页面。', prs: [523] },
      { type: 'improved', area: 'systems', text: '业务系统操作缺权限时单独说明缺哪项、怎么申请，不再和「操作不存在」混在一起。', prs: [518] },
      { type: 'fixed', area: 'systems', text: 'Antigravity 可以经 OAuth 登录业务系统目录 MCP。', prs: [519] },
      { type: 'new', area: 'console', text: '统计页新增「今日 / 昨日使用情况」，只看一天时按小时画柱状图。', prs: [508, 515] },
      { type: 'new', area: 'console', text: 'AI 员工列表的「进行中任务」可以点开，看每条的开始时间、运行时长和触发人。', prs: [539, 540] },
      { type: 'improved', area: 'console', text: '任务页「经过」按轮倒序、评论框放到最上面，刚发的评论马上排在最上；人名和 AI 员工标成小胶囊，事件类型带标签。', prs: [507, 516, 529] },
    ],
  },
  {
    date: '2026-12-01',
    title: '调度员一键建任务群并推到终点，本机一条命令装业务系统 MCP',
    items: [
      { type: 'new', area: 'tasks', text: '私聊调度员说要做一件事，确认后一键建任务群：建群前定好需求负责人和技术负责人，逐个拉人并点名拉不进的人，缺飞书权限时说清是哪一项。', prs: [500, 501, 502] },
      { type: 'new', area: 'tasks', text: '调度员管理自己建的任务群：拉人、群公告、置顶、群信息、发言权限、移人、标签页，解散要人确认。', prs: [503, 504] },
      { type: 'new', area: 'tasks', text: '调度员定时巡检、把事推到终点：开发任务以上线为终点，合并、发布由人拍板；过了截止时间会被叫醒。', prs: [505, 506] },
      { type: 'new', area: 'tasks', text: 'AI 员工卡住时可以把事交到具体的人手上；人评论或回答后自动接着做，调度员派的任务也一样。', prs: [483, 484] },
      { type: 'fixed', area: 'tasks', text: '任务进展卡不再停在发出那一刻，卡上的提交按钮不再点了没用。', prs: [499] },
      { type: 'new', area: 'systems', text: 'coreman mcp install 一条命令把业务系统目录 MCP 装进本机的 Claude Code、Codex、OpenCode 和 Antigravity，登录一次即可，地址没变时保留原来的登录。', prs: [487, 494, 495, 496] },
      { type: 'improved', area: 'systems', text: '批量写操作不再 24 小时后删除，留着方便查问题。', prs: [488] },
      { type: 'new', area: 'runtime', text: 'Claude 席位支持长期令牌登录，一年内不用重新登录。', prs: [486] },
      { type: 'new', area: 'platform', text: '首次上手：快速体验版一个 Compose 文件起全套，进管理台跟着四步引导走。', prs: [498] },
      { type: 'fixed', area: 'feishu', text: '带 @ 的回复里不再露出卡片块的原文。', prs: [485] },
    ],
  },
  {
    date: '2026-11-30',
    title: '额度用完时自动换运行时，新增自动切换记录页和一键迁出节点',
    items: [
      { type: 'new', area: 'runtime', text: '运行时额度用完时自动换：先换同一台机器上的备用席位，再换同一种 AI 的其他机器，都不行才换另一种 AI；被额度打断的消息会接着做完，没有余量时排队等额度恢复并告诉发消息的人。', prs: [456, 457, 458] },
      { type: 'improved', area: 'runtime', text: '额度按账号记，换了席位之后各处显示的账号和余量跟着变；备用席位可以单独刷新额度。', prs: [456] },
      { type: 'new', area: 'runtime', text: '换运行时可以带上更多：同一种 AI 换机器时接着原会话聊、共享盘上换机器只改绑定，跨存储换机只传有变化的文件、依赖目录能带就带；这几项默认关闭，由平台管理员打开。', prs: [460, 464, 469, 473] },
      { type: 'improved', area: 'runtime', text: '换到另一种 AI 之后，可以由摘要模型写一份接续摘要交给新会话；续跑时看得到被打断那一轮做过哪些操作。', prs: [474] },
      { type: 'new', area: 'console', text: '管理台新增「自动切换记录」页；运行时页可以一键迁出一台节点上的全部 AI 员工；换运行时的预检会说明属于哪一种换法、各会话预计怎么接上。', prs: [475] },
      { type: 'new', area: 'platform', text: '可以设一个默认团队，通讯录同步新建的成员没命中部门规则时自动归入。', prs: [472] },
      { type: 'new', area: 'console', text: '管理台新增「版本更新」页，按天列出新功能、改进和修复；左侧菜单拆出「我的」分组。', prs: [470, 471] },
      { type: 'improved', area: 'runtime', text: '换运行时在等进行中的任务结束时，写明是谁发起的，方便找人停下。', prs: [481] },
      { type: 'fixed', area: 'runtime', text: '修复一轮正常结束却提示「AI 连接错误」的问题。', prs: [482] },
      { type: 'improved', area: 'systems', text: '成员写操作的 Tower 审批单改用富文本，写明环境、影响和回滚办法。', prs: [479] },
    ],
  },
  {
    date: '2026-11-29',
    title: '任务页能直接叫 AI 员工开工，新增 Antigravity 运行时，知识库上管理台',
    items: [
      { type: 'new', area: 'tasks', text: '任务页可以直接叫 AI 员工开工，新建和指派时默认「现在开工」；开工不用先私聊，过程里写明是谁做的。', prs: [445, 452] },
      { type: 'new', area: 'tasks', text: '任务详情可以跟进遗留事项，列出定过的事、接下来会找你的事，步骤分阶段，没在动的任务会被标出来。', prs: [453] },
      { type: 'improved', area: 'tasks', text: '任务列表默认不列自动记录；首页新增「我发起、还在进行的」；交付后的「一句话」写结果并用大字显示。', prs: [448, 450] },
      { type: 'new', area: 'tasks', text: 'AI 员工在私聊里也能建任务，建的人在确认卡上点确认才会真正建出来。', prs: [466] },
      { type: 'new', area: 'runtime', text: '新增 Antigravity 运行时，支持在管理台登录和多席位；运行时列表改为每个后端一列。', prs: [454, 459] },
      { type: 'improved', area: 'runtime', text: '换运行时体验修复（全自动切换第 0 期）；登录失效原因改为鼠标悬停查看。', prs: [451, 461] },
      { type: 'new', area: 'tasks', text: '调度员知识库：读群对话、支持黑名单与清除、每日体检与通知，并有了管理台页面；还会读发到群里的定时任务和业务系统调用统计。', prs: [462, 468] },
      { type: 'improved', area: 'tasks', text: '知识库抽取只留调度员用得上的事实，单批加大到 6 万字，知识库回合用掉的额度当场记上。', prs: [447, 449, 455] },
      { type: 'fixed', area: 'feishu', text: '回复卡片副标题不再和正文第一行重复，思考预览截断更清楚。', prs: [463] },
      { type: 'improved', area: 'platform', text: '命令行补齐知识库与任务遗留事项命令，并加了「管理接口都有命令行」的守门测试。', prs: [465, 467] },
    ],
  },
  {
    date: '2026-11-28',
    title: '群里发起的事在群里看得到进展，调度员可以自己牵头一个目标',
    items: [
      { type: 'new', area: 'tasks', text: '群聊调度员可以自己牵头一个需要多个 AI 员工接力的目标；所在运行时额度用完时会在群里说明。', prs: [419, 420] },
      { type: 'new', area: 'feishu', text: '群里发起的事在群里能看到进展：一件事只有一张卡，分块写全貌，问题和按钮并进卡里，被顶上去时挪到最新位置。', prs: [423, 426, 428] },
      { type: 'improved', area: 'tasks', text: '牵头的事少打扰人：授权跟着目标走、不再私信、给出待办清单、等人时提醒；确认项挂在所属任务下，办完的卡只写结论和待处理的事。', prs: [427, 429] },
      { type: 'improved', area: 'feishu', text: '群里的提问卡真正 @ 到被问的人；要人表态的事只走卡上的按钮，被等的人回话不再被漏掉；窄屏手机上按钮不被截断。', prs: [425, 430, 431, 433] },
      { type: 'new', area: 'feishu', text: '群里能直接读和改 AI 员工自己近期建的飞书文档；群聊旁听读得到别的机器人发的卡片正文。', prs: [418, 432] },
      { type: 'new', area: 'feishu', text: '群里真人只有发话人自己时，完全按私聊处理（可用本人的飞书工具）。', prs: [436, 438] },
      { type: 'new', area: 'tasks', text: '任务详情改成独立页面：首屏是全貌、宽屏两栏、名词带解释，子任务成表格；任务编号可点并标出状态。', prs: [422, 435, 439, 441, 444] },
      { type: 'new', area: 'tasks', text: '调度员认得出群里提到的任务并能叫开工；任务身份规则：谁启动就以谁的身份做。', prs: [440] },
      { type: 'new', area: 'tasks', text: '调度员知识库第一期：每天从规则文档与任务里抽取、过滤、编译成团队 Wiki。', prs: [442, 443] },
      { type: 'new', area: 'platform', text: 'MCP 端点支持 2026-07-28 无状态协议、任务扩展，授权流程补齐。', prs: [424] },
      { type: 'fixed', area: 'feishu', text: '后台还有任务在跑时，本人接着发的回复不再被标成「✅ 回复已生成」。', prs: [434] },
    ],
  },
  {
    date: '2026-11-27',
    title: '运行时额度展示更直观',
    items: [
      { type: 'improved', area: 'console', text: 'AI 员工列表的运行时下方总是显示 7 天额度。', prs: [416] },
      { type: 'improved', area: 'runtime', text: '同一账号的多个运行时，额度联动刷新。', prs: [417] },
    ],
  },
  {
    date: '2026-11-26',
    title: '统计看每日 Token，命令行追平管理台',
    items: [
      { type: 'new', area: 'feishu', text: '管理员私聊 AI 员工时，会提醒并一键补齐飞书应用缺少的权限。', prs: [405] },
      { type: 'improved', area: 'systems', text: '成员写操作确认：常用审批系统的人先在审批系统里批，修复确认卡点击丢失和结果轮询报错。', prs: [406, 407] },
      { type: 'new', area: 'console', text: '使用统计和首页图表显示每日 Token 用量；AI 员工列表显示后端图标、设备图标和额度告警。', prs: [409, 412] },
      { type: 'new', area: 'systems', text: '业务系统可以在登记的写操作范围内静默跑 API 任务；群承接下拉框优先列出员工所在的群，表格显示群名。', prs: [413, 414, 415] },
      { type: 'improved', area: 'platform', text: '命令行补齐与管理台的剩余差距，任务命令跟上任务平台接口；告诉 AI 员工如何使用任务平台。', prs: [408, 410, 411] },
    ],
  },
  {
    date: '2026-11-25',
    title: '任务平台三期上线，业务系统可以代员工发起任务',
    items: [
      { type: 'new', area: 'tasks', text: '任务页扩成人与 AI 员工之间的任务平台：Agent 能派活给人和别的 Agent、子任务结果回流，统一账本、截止提醒与统计，人工求助也并进账本。', prs: [389, 392, 393, 394] },
      { type: 'improved', area: 'tasks', text: '任务列表显示创建时间，详情改为宽弹窗，点开任务不再刷新列表。', prs: [395, 397] },
      { type: 'new', area: 'systems', text: '业务系统可以代员工发起 API 任务：独立会话、结果发到员工私聊，可写业务系统、可带图片，撞额度时排队重跑并去重；也可以投递到群。', prs: [382, 383, 384, 385, 386, 387, 401] },
      { type: 'new', area: 'systems', text: 'API 调用方可以列出未完成的任务并批量取消。', prs: [403] },
      { type: 'new', area: 'platform', text: '成员本机接入：OAuth 授权服务器、目录 MCP 按人鉴权和代调用、通用 OIDC 登录；`coreman login` 以本人身份远程操作。', prs: [390, 391, 398, 404] },
      { type: 'new', area: 'systems', text: '业务系统区分真实环境与测试环境；平台代理支持请求头参数、整文件请求体，读操作超时放宽到 60 秒。', prs: [396, 400] },
      { type: 'new', area: 'feishu', text: 'AI 员工能看飞书文档里的图片。', prs: [402] },
      { type: 'new', area: 'platform', text: '文档站新增「业务系统代员工调用 AI 员工」和「命令行 coreman」两页，目录 MCP 加快速开始。', prs: [388, 399] },
    ],
  },
  {
    date: '2026-11-24',
    title: '显示时区可切换',
    items: [
      { type: 'new', area: 'console', text: '顶栏可切换显示时区（北京 / 美国东部 / 美国西部），默认跟随系统时区。', prs: [378, 379, 381] },
      { type: 'new', area: 'assistant', text: '「我的助理」状态里加「暂停使用」开关。', prs: [376] },
      { type: 'fixed', area: 'runtime', text: '开发预览服务器崩了会自己重启；macOS 节点登记后没拉起进程时自动拉起；Codex 回退默认模型改为 gpt-6.2-sol。', prs: [371, 372, 375] },
    ],
  },
  {
    date: '2026-11-23',
    title: '长任务完成提醒改版，Claude 后台任务不再被截断',
    items: [
      { type: 'new', area: 'feishu', text: '飞书长任务完成后，在提问人的消息流里用卡片提醒：按群一张，点开定位到回复并自动删除，私聊不建卡。', prs: [364, 365] },
      { type: 'improved', area: 'runtime', text: 'Claude 后台任务改为「后台阶段」，由平台控制等待并逐条通知，不再 10 分钟被杀。', prs: [368, 370] },
      { type: 'improved', area: 'feishu', text: '回复里发文件只链接工作目录里真实存在的文件。', prs: [363] },
      { type: 'fixed', area: 'runtime', text: '额度切换卡不再推荐健康检查失败的运行时。', prs: [367] },
      { type: 'fixed', area: 'console', text: '个人助理管理页标题与刷新按钮重叠。', prs: [366] },
    ],
  },
  {
    date: '2026-11-22',
    title: '个人凭证可以多个员工共用',
    items: [
      { type: 'new', area: 'console', text: '个人凭证可以给多个 AI 员工共用，表单里可以选已有凭证；「我的凭证」支持改名。', prs: [359, 360] },
      { type: 'improved', area: 'assistant', text: '「从现在开始」弹框说明清理范围，另加「彻底清空」。', prs: [361] },
      { type: 'improved', area: 'platform', text: '系统提示词结构整理：去重、加边界、统一标题层级。', prs: [362] },
    ],
  },
  {
    date: '2026-11-21',
    title: '开发预览更快更稳，富卡片不再整块降级',
    items: [
      { type: 'improved', area: 'runtime', text: '开发环境预览：改完先回链接、只跑相关检查，完整检查挪到推送前；隧道改为多路复用加保活，不再空闲后 404。', prs: [351, 353, 354, 356] },
      { type: 'fixed', area: 'feishu', text: '富卡片标签颜色宽松解析、内容超限时截断，不再整块降级成 JSON；提示词写明可用颜色。', prs: [355, 357, 358] },
      { type: 'fixed', area: 'feishu', text: '思考面板两个按钮统一高度。', prs: [352] },
    ],
  },
  {
    date: '2026-11-20',
    title: '开发模式支持开发环境预览，助理知识库对接 Obsidian',
    items: [
      { type: 'new', area: 'runtime', text: '开发模式的开发环境预览：节点隧道 + coreman-dev，改代码几秒内在预览链接里可见（热更新）。', prs: [345, 346, 347, 348, 349, 350] },
      { type: 'new', area: 'assistant', text: '个人助理跟进状态改为五态流转，可补充、改期、按原因关闭并沉淀进知识库。', prs: [343] },
      { type: 'new', area: 'assistant', text: '个人助理知识库对接 Obsidian 笔记：双链与反链、改名同步链接、网页渲染、每周体检。', prs: [344] },
    ],
  },
  {
    date: '2026-11-19',
    title: '飞书对话体验第二批，个人助理「从现在开始」',
    items: [
      { type: 'new', area: 'feishu', text: '飞书对话体验：流式卡片停止按钮（在思考面板里）、列表预览显示进度、重置会话发分割线；表单/来源/折叠、按设备排版、链接预览、音视频等第二批改进。', prs: [335, 340, 342] },
      { type: 'new', area: 'assistant', text: '个人助理：能力缺口与申请代办；按会话划出托管范围，飞书授权可选只群聊或只单聊。', prs: [326, 328] },
      { type: 'new', area: 'assistant', text: '个人助理加「从现在开始」：一键清掉积压事项正式启用；不再打「打字中」表情。', prs: [327, 331, 334] },
      { type: 'improved', area: 'assistant', text: '「我的助理」页交互与版式整体打磨：重点群按名字选、时区三选一、访问记录改版。', prs: [332, 333] },
      { type: 'improved', area: 'systems', text: '批量写操作 50 项以内不再试跑，批次页显示耗时。', prs: [337, 341] },
    ],
  },
  {
    date: '2026-11-18',
    title: '个人助理事项总表，批量写操作撑到 5 万项',
    items: [
      { type: 'new', area: 'assistant', text: '个人助理事项总表：谁在办、是否停滞一目了然，飞书「看板」与摘要改版。', prs: [321] },
      { type: 'new', area: 'systems', text: '批量任务页：发起人和员工成员可看进度和每一项明细；平台代理的批量上限、单轮上限与限速按系统设置，批量最多 5 万项。', prs: [320, 322] },
      { type: 'new', area: 'console', text: '模型目录换新版本一步完成（管理台 + 命令行），内置 GPT-6.2 价格。', prs: [319] },
      { type: 'fixed', area: 'runtime', text: '换运行时时，开发模式员工的 Claude 会话按 worktree 路径迁移。', prs: [318] },
    ],
  },
  {
    date: '2026-11-17',
    title: '批量写操作可试跑、可暂停，统计补算成本',
    items: [
      { type: 'new', area: 'systems', text: '批量写操作：先试跑、自动暂停、继续与重试、提醒，管理台有批次列表；确认卡带真实参数、有进度条。', prs: [308, 309] },
      { type: 'improved', area: 'systems', text: '业务系统调用防范：免确认直写加限制、单项确认可追查、没人点名的轮次不下发令牌。', prs: [312] },
      { type: 'new', area: 'console', text: '使用统计内置官方模型价格并补算历史成本；AI 员工列表显示进行中的任务。', prs: [310, 311, 313] },
      { type: 'improved', area: 'feishu', text: '重置指令增加「重置会话」，修复飞书机器人菜单配置失败。', prs: [314, 315] },
    ],
  },
  {
    date: '2026-11-16',
    title: '平台代理支持批量写操作',
    items: [
      { type: 'new', area: 'systems', text: '平台代理批量写操作：一次确认最多 1000 项，后台串行执行。', prs: [307] },
      { type: 'fixed', area: 'feishu', text: '修复个人工具下载图片时的对象存储签名失败（502）。', prs: [305] },
    ],
  },
  {
    date: '2026-11-15',
    title: '个人助理越用越懂你',
    items: [
      { type: 'new', area: 'assistant', text: '打回意见闭环：确认卡可打回重写，意见记进置顶页；从你自己说过的话里提取待跟进、重点人和每日/每周例行。', prs: [294, 296] },
      { type: 'improved', area: 'assistant', text: '重点群机器人消息交回、「要不要回」规则；审批单单列承诺与未核实的推断，改为富文本版式。', prs: [295, 303] },
      { type: 'new', area: 'feishu', text: '读消息取卡片原文、先看图再判断、新增读表情工具；个人工具能展开合并转发并下载其中的图片和文件。', prs: [299, 301] },
      { type: 'improved', area: 'feishu', text: '卡片按钮点击后的提示按按钮给出文案；业务系统确认卡按字节精简，被飞书拒收时告诉提问人并作废那一批。', prs: [290, 297, 298] },
      { type: 'improved', area: 'console', text: '会话查看页：历史一次渲染并直接到底，往上翻才停止跟随。', prs: [304] },
      { type: 'fixed', area: 'runtime', text: '流式内容带 NUL 时收尾失败、续聊开头收到空结果导致回复不实时等问题。', prs: [292, 300, 302] },
    ],
  },
  {
    date: '2026-11-14',
    title: '个人助理二三期、全局技能、局域网直连换机',
    items: [
      { type: 'new', area: 'assistant', text: '个人助理第 2、3 期：盯消息、知识库、待跟进、子任务、调度公共员工，以及「我的助理」页；默认全天候。', prs: [272, 274] },
      { type: 'new', area: 'assistant', text: '个人助理少打扰：摘要、免打扰、在场确认卡与合单审批；真正紧急的汇报穿透免打扰；还有一页图画故事介绍。', prs: [285, 288, 289] },
      { type: 'improved', area: 'assistant', text: '写操作安全：所有者在场时出确认卡，不在场时提交所有者审批。', prs: [275, 276] },
      { type: 'new', area: 'skills', text: '全局技能：在目录里勾选一次，所有普通 AI 员工自动安装。', prs: [277, 278, 284] },
      { type: 'new', area: 'systems', text: '平台代理的写操作改为飞书确认卡执行（面向业务人员的文案），大结果与文件转存对象存储；支持上传与导入；每轮调用上限放大。', prs: [273, 280, 282, 283, 291] },
      { type: 'new', area: 'runtime', text: '换机复制改为整包传输；同一网络区的节点之间走局域网直连，上限放宽到 20 万个文件或 32G。', prs: [270, 271, 279, 286, 287] },
      { type: 'improved', area: 'console', text: '切换运行时弹框用图标区分 Claude/Codex，加「只看容量充足」筛选。', prs: [281] },
    ],
  },
  {
    date: '2026-11-13',
    title: '个人助理第一期：以本人身份接管飞书',
    items: [
      { type: 'new', area: 'assistant', text: '个人助理第 1 期：以本人身份接管飞书；卡片按钮用完即撤，审批系统可配名称与链接。', prs: [264, 268, 269] },
      { type: 'improved', area: 'feishu', text: '状态行和进展消息的时间按看的人设备时区显示。', prs: [265, 267] },
      { type: 'fixed', area: 'runtime', text: 'Codex 席位登录成功后不再误报「登录已过期」。', prs: [266] },
    ],
  },
  {
    date: '2026-11-12',
    title: '飞书话题有自己的会话',
    items: [
      { type: 'new', area: 'feishu', text: '群话题有自己的会话，可选择从群会话分叉出来。', prs: [261] },
      { type: 'fixed', area: 'runtime', text: '运行时中断不再计入模型健康，控制连接丢失的诊断信息不再出现在回复里。', prs: [258, 260] },
    ],
  },
  {
    date: '2026-11-11',
    title: '长任务卡片显示死活',
    items: [
      { type: 'new', area: 'feishu', text: '飞书长任务卡片显示死活：状态行、静默提示、等待说明、中断标红。', prs: [254, 255] },
      { type: 'improved', area: 'feishu', text: '排队卡片点击后有看得见的反馈；「看进度」即放弃排队消息，换成进度卡。', prs: [251, 253] },
    ],
  },
  {
    date: '2026-11-10',
    title: '规则文档每日备份，飞书卡片显示任务清单',
    items: [
      { type: 'new', area: 'feishu', text: '飞书卡片显示 AI 员工自己的任务清单；读得懂别的机器人发的卡片。', prs: [240, 243] },
      { type: 'new', area: 'platform', text: 'AI 员工规则放进 AGENTS.md + docs/，每天备份到 GitHub。', prs: [245, 246] },
      { type: 'improved', area: 'feishu', text: '「上一条还在处理」卡片把「等它做完」放第一并增加取消；回复期间到的消息在回复后作为一批判断。', prs: [248, 249] },
      { type: 'fixed', area: 'runtime', text: '仓库还没有提交时，开发模式会话直接在原目录运行，不再卡死。', prs: [247] },
    ],
  },
  {
    date: '2026-11-09',
    title: '飞书授权融入使用过程',
    items: [
      { type: 'new', area: 'feishu', text: '飞书授权融入使用过程：用到时自动触发授权并续接；群聊支持以提问人身份写入。', prs: [237] },
      { type: 'improved', area: 'feishu', text: '排队的消息合成一轮处理，等太久的开工前先确认；调度员派的任务追问时接回原会话，有人 @ AI 员工时调度员不介入。', prs: [229, 232, 234] },
      { type: 'new', area: 'platform', text: '新增无平台身份的服务用户，告警来源可以以服务用户启动只读回合。', prs: [231, 238, 239, 241] },
      { type: 'improved', area: 'systems', text: '加强持令牌直连业务系统时的写操作确认规则。', prs: [233] },
    ],
  },
  {
    date: '2026-11-08',
    title: '文档站上线，换运行时改为后台作业',
    items: [
      { type: 'new', area: 'platform', text: '文档站 /docs：人看网页，AI 读 llms.txt 和各页 Markdown。', prs: [221] },
      { type: 'new', area: 'runtime', text: '换运行时改为后台作业：不要求空闲，等当前一轮跑完，中断自动恢复。', prs: [218] },
      { type: 'new', area: 'systems', text: '匿名只读的业务系统操作目录 MCP：在本机用自己的令牌直连业务系统。', prs: [219, 220, 227] },
      { type: 'improved', area: 'feishu', text: '群里读飞书文档更顺：读不到直接以提问人身份读，授权完成自动续接；提问人也打不开时提示去申请权限。', prs: [222, 223, 224] },
      { type: 'improved', area: 'runtime', text: 'Claude 单条消息的工具轮数上限调到 200，群里有别的 AI 员工时长任务不再被截停。', prs: [226, 228, 230] },
    ],
  },
  {
    date: '2026-11-07',
    title: '小改进',
    items: [
      { type: 'improved', area: 'feishu', text: '「上一条还在处理」卡片按钮竖排。', prs: [217] },
    ],
  },
  {
    date: '2026-11-06',
    title: '通过 API 驱动 AI 员工，新消息排队可选择',
    items: [
      { type: 'new', area: 'systems', text: '通过 API 驱动 AI 员工：个人令牌、飞书会话承接、群别名。', prs: [207, 208] },
      { type: 'new', area: 'feishu', text: '上一条还在处理时发新消息，改为排队并让你选择停下还是等待。', prs: [209, 213] },
      { type: 'new', area: 'feishu', text: '飞书群里读文档：本群看得到的用应用身份读，其余由提问人逐篇放行；飞书链接不再用浏览器打开。', prs: [210, 215] },
      { type: 'improved', area: 'tasks', text: '调度员更快给反馈：一开始就打「处理中」表情，派单后在群里说交给谁。', prs: [212, 214, 216] },
      { type: 'improved', area: 'runtime', text: '记录运行时实际使用的模型身份。', prs: [211] },
    ],
  },
  {
    date: '2026-11-05',
    title: '命令行覆盖管理后台全部页面',
    items: [
      { type: 'new', area: 'platform', text: '管理命令覆盖管理后台全部页面。', prs: [205] },
      { type: 'fixed', area: 'runtime', text: '保留运行时健康与额度的来源，兼容旧席位数据。', prs: [198] },
    ],
  },
  {
    date: '2026-11-04',
    title: '飞书可用范围实时管理',
    items: [
      { type: 'new', area: 'feishu', text: '飞书可用范围改为在 CoreMan 实时查看与增量增删，开通一次即可管理所有机器人，并提供命令行。', prs: [201, 202] },
      { type: 'improved', area: 'tasks', text: '求助参数超长时给出字段级说明并允许改正重提。', prs: [200] },
      { type: 'new', area: 'runtime', text: '开发模式允许经按本人授权判断的工具合并 PR。', prs: [199] },
    ],
  },
  {
    date: '2026-11-03',
    title: '运行时人人可注册，调度员第二期',
    items: [
      { type: 'new', area: 'runtime', text: '运行时人人可注册，支持公开或私有；运行时席位开放给 AI 委员会。', prs: [191, 192] },
      { type: 'improved', area: 'runtime', text: '运行时列表用推理检查识别登录失效，账号被暂停也算登录失效。', prs: [193, 195] },
      { type: 'new', area: 'tasks', text: '群聊调度员第二期：开启后交接给执行员工、完成回报；按需跟进，简单的事不出编号。', prs: [196, 197] },
      { type: 'new', area: 'feishu', text: '飞书个人工具支持多维表格批量修改。', prs: [194] },
      { type: 'fixed', area: 'platform', text: '进程配置打印时不再带出密钥。', prs: [161] },
    ],
  },
  {
    date: '2026-11-02',
    title: '群聊调度员第一期，新增 OpenCode 运行时',
    items: [
      { type: 'new', area: 'tasks', text: '群聊调度员第一期：两段调度试运行，记成任务，管理台有任务页。', prs: [183, 187] },
      { type: 'new', area: 'runtime', text: '新增 OpenCode 运行时，能力对齐 Codex。', prs: [182] },
      { type: 'new', area: 'feishu', text: '机器人协作不用配置伙伴，同群的 AI 员工都能互相求助。', prs: [181] },
      { type: 'improved', area: 'feishu', text: '群聊旁听像旁听的同事一样接话：只答不做、先回一句、换人 @ 排队。', prs: [180] },
      { type: 'improved', area: 'runtime', text: 'Codex 长会话由驱动提前压缩并提示用户，重连提示不再算失败；切换弹框状态改用心跳。', prs: [185, 186, 188] },
    ],
  },
  {
    date: '2026-11-01',
    title: '飞书群聊旁听，业务系统 MCP 交付，运行时多席位',
    items: [
      { type: 'new', area: 'feishu', text: '飞书群聊旁听：不 @ 也能在该说话时主动说话；开启前检查权限并可就地扫码补齐，被叫名字时回应，同群只让最合适的机器人接。', prs: [175, 176, 177, 178, 179] },
      { type: 'new', area: 'systems', text: '业务系统支持 MCP 交付：按发言者签发令牌挂载 MCP，授权时自动安装配套技能。', prs: [171, 172] },
      { type: 'new', area: 'runtime', text: '运行时支持多席位切换，列表显示登录账号邮箱，统一显示为「节点名 / 类型」。', prs: [170, 173] },
      { type: 'fixed', area: 'console', text: '发布后菜单点击没反应的问题（懒加载分片失效时整页刷新）。', prs: [174] },
    ],
  },
  {
    date: '2026-10-29',
    title: '切换运行时逐步显示进度',
    items: [
      { type: 'improved', area: 'runtime', text: '切换运行时：自动检查目标目录，共享盘处理方式统一，逐步显示进度；列表显示节点来源 IP。', prs: [166, 169] },
      { type: 'fixed', area: 'feishu', text: '飞书卡片副标题改到正文第一行，手机窄屏不再截断。', prs: [167] },
      { type: 'fixed', area: 'runtime', text: 'Claude 健康检查用驱动默认模型，CLI 返回错误结果时记为不可用。', prs: [168] },
    ],
  },
  {
    date: '2026-10-28',
    title: 'Claude 健康检查更频繁',
    items: [
      { type: 'improved', area: 'runtime', text: 'Claude 健康检查全天每 15 分钟一次，对话刚刷新过额度时跳过。', prs: [165] },
    ],
  },
  {
    date: '2026-10-26',
    title: '通讯录定时同步',
    items: [
      { type: 'new', area: 'platform', text: '通讯录定时全量同步，同步命令支持飞书。', prs: [162] },
    ],
  },
  {
    date: '2026-10-25',
    title: '业务系统操作目录改版',
    items: [
      { type: 'improved', area: 'systems', text: '操作目录分层浏览、分页统计，搜索结果分层排序并标出可调用。', prs: [160] },
    ],
  },
  {
    date: '2026-10-22',
    title: '换运行时共用记忆',
    items: [
      { type: 'new', area: 'runtime', text: '记忆放进工作目录，Claude 与 Codex 读写同一份，换运行时不丢记忆。', prs: [158] },
      { type: 'improved', area: 'runtime', text: '识别 Codex 撞额度、更新切换回执，并说明换机被哪些任务挡住。', prs: [159] },
    ],
  },
  {
    date: '2026-10-21',
    title: '换运行时更平滑，额度直接显示',
    items: [
      { type: 'new', area: 'console', text: '运行时列表直接显示额度与重置时间，切换运行时弹框加宽。', prs: [152] },
      { type: 'improved', area: 'runtime', text: '换运行时默认保留目录、续聊兜底，共享盘不重装技能；Codex 换机后原生续聊。', prs: [156, 157] },
      { type: 'fixed', area: 'runtime', text: '换运行时失败后员工继续在原运行时工作，不再静默排队。', prs: [153] },
      { type: 'fixed', area: 'console', text: '多选搜索框选中后清掉输入的关键字。', prs: [155] },
    ],
  },
  {
    date: '2026-10-20',
    title: '换运行时支持共享存储',
    items: [
      { type: 'improved', area: 'runtime', text: '换运行时：仓库在目标节点重新克隆、会话随之迁移，失败原因原样透出；源和目标共用共享存储时不复制工作目录。', prs: [146, 149, 150] },
      { type: 'new', area: 'runtime', text: '开发模式：本人明确要求时可用本人凭证合并 PR。', prs: [151] },
    ],
  },
  {
    date: '2026-10-19',
    title: '额度随对话带回',
    items: [
      { type: 'improved', area: 'runtime', text: 'Claude/Codex 额度随对话带回并写库，不再单独探测。', prs: [144] },
      { type: 'fixed', area: 'console', text: '续聊轮次把会话累计用量记成单轮，导致统计虚高。', prs: [145] },
    ],
  },
  {
    date: '2026-10-18',
    title: '云签名代理',
    items: [
      { type: 'new', area: 'systems', text: '云签名代理：云账号密钥只留在服务端，高风险写操作经审批后执行。', prs: [143] },
    ],
  },
  {
    date: '2026-10-17',
    title: '开发模式上线',
    items: [
      { type: 'new', area: 'runtime', text: '开发模式：Git 工作目录按会话建 worktree，改动走 PR 合进主干。', prs: [142] },
    ],
  },
  {
    date: '2026-10-16',
    title: '运行时页刷新不闪',
    items: [
      { type: 'improved', area: 'console', text: '运行时页定时刷新改为静默局部更新。', prs: [141] },
    ],
  },
  {
    date: '2026-10-15',
    title: '技能本地安装，换机覆盖规则',
    items: [
      { type: 'new', area: 'skills', text: '技能目录支持本地安装命令，平台管理员可导出环境变量明文。', prs: [140] },
      { type: 'improved', area: 'runtime', text: '换机复制时整体覆盖目标目录并带上 .git，记忆以源为准，装过的技能全部重装。', prs: [139] },
    ],
  },
  {
    date: '2026-10-14',
    title: '群聊里管理自己的定时任务',
    items: [
      { type: 'new', area: 'feishu', text: '群聊里也能以发言人身份创建和管理本人的定时任务。', prs: [135] },
      { type: 'improved', area: 'systems', text: '业务系统令牌签发失败时，给出用户能照做的说明。', prs: [134] },
    ],
  },
  {
    date: '2026-10-13',
    title: '新工作目录自带 .gitignore',
    items: [
      { type: 'improved', area: 'runtime', text: '新机器人工作目录初始化时写入 .gitignore，技能与 MCP 配置随仓库提交。', prs: [133] },
    ],
  },
  {
    date: '2026-10-12',
    title: '技能仓库支持 MCP 服务',
    items: [
      { type: 'new', area: 'skills', text: '技能仓库支持 MCP 服务，并支持 OAuth 授权（由节点上的 CLI 完成登录）。', prs: [129, 131, 132] },
      { type: 'improved', area: 'console', text: 'Git 变更面板加宽、按 Git 习惯着色；环境变量文本模式按 .env 语法解析。', prs: [128, 130] },
    ],
  },
  {
    date: '2026-10-11',
    title: '工作目录 Git 备份增强，统计改为全平台',
    items: [
      { type: 'improved', area: 'runtime', text: 'Git 备份区分空仓库与已有仓库，可用仓库最新版本还原；纳入 .claude，已装技能换机后自动重装。', prs: [122, 124, 125] },
      { type: 'improved', area: 'console', text: '使用统计改为全平台，用户排行默认展示并按 Token 排序；工作目录 Git 改为只读呈现。', prs: [126, 127] },
      { type: 'improved', area: 'console', text: '环境变量单值上限从 4000 调到 16000 字符。', prs: [123] },
    ],
  },
  {
    date: '2026-10-10',
    title: '服务器上的管理命令',
    items: [
      { type: 'new', area: 'platform', text: '新增管理命令：在服务器上执行管理后台常用操作。', prs: [120] },
    ],
  },
  {
    date: '2026-10-09',
    title: '技能一键升级，飞书网关内存大降',
    items: [
      { type: 'new', area: 'skills', text: '技能目录一键升级：为已安装的员工重装技能并刷新环境变量。', prs: [116, 118] },
      { type: 'improved', area: 'feishu', text: '飞书网关内存占用按机器人数大幅下降。', prs: [119] },
      { type: 'improved', area: 'console', text: '模型列表每条产品线只保留最新的 Claude 模型。', prs: [117] },
    ],
  },
  {
    date: '2026-10-08',
    title: '登录页扫码优先',
    items: [
      { type: 'new', area: 'console', text: '登录页直接内嵌飞书 / 企业微信二维码扫码登录。', prs: [113] },
      { type: 'improved', area: 'platform', text: '系统提示词拆成固定部分和每轮部分，提高缓存命中。', prs: [114, 115] },
    ],
  },
  {
    date: '2026-10-07',
    title: '业务系统操作目录与平台代理调用',
    items: [
      { type: 'new', area: 'systems', text: '业务系统操作目录（第一期）与平台代理调用（第二期）；管理台提供业务系统 OpenAPI 接入规范。', prs: [108, 109, 110] },
      { type: 'new', area: 'systems', text: '调用破坏性或涉及资金的接口前先确认。', prs: [112] },
      { type: 'improved', area: 'console', text: 'AI 员工的权限与能力面板、业务系统开关说明改为就地展示；浏览器工具栏用主色调。', prs: [100, 101, 102, 103, 104, 111] },
      { type: 'improved', area: 'platform', text: '按当前模型重写默认提示词各段。', prs: [106, 107] },
    ],
  },
  {
    date: '2026-10-06',
    title: '业务令牌外部签发方',
    items: [
      { type: 'new', area: 'systems', text: '业务系统令牌可由外部签发方签发，并记录每次签发便于追查。', prs: [97, 99] },
    ],
  },
  {
    date: '2026-10-05',
    title: '一次性凭证，富卡片默认用块',
    items: [
      { type: 'new', area: 'console', text: '一次性凭证：用完即丢，不保存。', prs: [96] },
      { type: 'improved', area: 'feishu', text: '模型默认用卡片块组织回复。', prs: [95] },
    ],
  },
  {
    date: '2026-10-04',
    title: 'Codex 默认 GPT-6.1 Sol，回复内嵌生成图片',
    items: [
      { type: 'improved', area: 'runtime', text: 'Codex 默认模型改为 GPT-6.1 Sol。', prs: [93] },
      { type: 'new', area: 'feishu', text: 'Codex 员工生成的图片直接显示在回复卡片里。', prs: [94] },
    ],
  },
  {
    date: '2026-10-03',
    title: '个人凭证与输出详细度',
    items: [
      { type: 'new', area: 'console', text: '个人凭证：AI 员工通过安全表单向你索取密钥，按员工和人加密保存。', prs: [92] },
      { type: 'new', area: 'platform', text: '输出详细度从「极简」到「详细」四档，Claude 与 Codex 都生效。', prs: [91] },
    ],
  },
  {
    date: '2026-10-01',
    title: '审批技能的安全约束可选',
    items: [
      { type: 'improved', area: 'skills', text: '审批类技能的安全约束改为可选项。', prs: [90] },
    ],
  },
  {
    date: '2026-09-29',
    title: '引用消息看得更全',
    items: [
      { type: 'improved', area: 'feishu', text: '模型拿到引用消息的完整内容，引用卡片里的表格按飞书显示的样子读。', prs: [83, 84] },
      { type: 'improved', area: 'feishu', text: '「连接飞书」新增不读消息的档位，卡片更短；长连接断了更快重连。', prs: [88, 89] },
    ],
  },
  {
    date: '2026-09-27',
    title: '飞书富卡片',
    items: [
      { type: 'new', area: 'feishu', text: '回复渲染为飞书 Card 2.0 富卡片，按块流式输出，支持按钮、一键选择和人员。', prs: [76, 79, 80] },
      { type: 'improved', area: 'runtime', text: '默认模型改为 Claude Opus 5.5 和 GPT-6 Sol。', prs: [81] },
      { type: 'fixed', area: 'console', text: '控制台登录续期时一并续 CSRF；工具调用后的文字另起一段。', prs: [77, 82] },
    ],
  },
  {
    date: '2026-09-26',
    title: '飞书员工向同事求助',
    items: [
      { type: 'new', area: 'feishu', text: '飞书 AI 员工可以向同事求助（群里 @、私聊、定时私聊）。', prs: [75] },
      { type: 'new', area: 'feishu', text: '回复里的图片原生显示，不再是坏链接。', prs: [71] },
      { type: 'improved', area: 'console', text: '定时任务编辑器整理并加常用周期快选；成员可以通过技能管理自己的定时任务；AI 员工概览页重新设计。', prs: [72, 73, 74] },
    ],
  },
  {
    date: '2026-09-24',
    title: '稳定性修复',
    items: [
      { type: 'fixed', area: 'runtime', text: 'Linux 节点 systemd 服务的工作目录写法；飞书通讯录空页面的兼容。', prs: [67, 68] },
    ],
  },
  {
    date: '2026-09-22',
    title: '看清节点的出站代理',
    items: [
      { type: 'new', area: 'console', text: '运行时页显示每个节点上 CLI 继承的出站代理。', prs: [63] },
    ],
  },
  {
    date: '2026-09-19',
    version: 'v0.2.0',
    title: 'v0.2.0：企业微信扫码建机器人，飞书个人工具',
    items: [
      { type: 'new', area: 'wecom', text: '新建 AI 员工时扫码创建企业微信机器人；每人扫码一个授权机器人，在私聊里一键绑定后使用个人企业微信工具。', prs: [42, 44, 50, 54] },
      { type: 'new', area: 'feishu', text: '飞书个人工具：日历、邮件、任务、文档、云空间文件等日常办公；所有者可以安排 AI 定时任务。', prs: [41, 59, 60, 61, 62] },
      { type: 'new', area: 'skills', text: '可以从目录中删除技能。', prs: [49] },
      { type: 'new', area: 'runtime', text: '推理强度支持 max，并按各模型文档补齐 xhigh/max。', prs: [57] },
      { type: 'improved', area: 'console', text: '每轮对话开始时就记录、结束时原地补全。', prs: [58] },
      { type: 'fixed', area: 'platform', text: '安全：发言者身份唯一、不可伪造、不外泄；带凭证的请求地址不进日志。', prs: [46, 56] },
    ],
  },
  {
    date: '2026-09-18',
    title: '技能从任意 Git 服务安装，工作目录可接管',
    items: [
      { type: 'new', area: 'skills', text: '目录里的技能可以从任意 Git 服务安装，列表里直接切换启用状态，安装失败显示原因。', prs: [21, 25, 27] },
      { type: 'new', area: 'runtime', text: '节点：固定的管理命令与一步替换安装、编辑所属团队与删除、显示 Git 白名单、修改项目主目录并校验 AI 登录状态。', prs: [18, 28, 33] },
      { type: 'new', area: 'runtime', text: '可以接管并共享已有的机器人工作目录。', prs: [31] },
      { type: 'new', area: 'feishu', text: '新增 /connect 内置命令；发言人可以查看自己的私聊会话；陌生成员扫码登录时自动同步。', prs: [26, 36, 37] },
      { type: 'new', area: 'systems', text: '业务系统令牌可用已有签发方的密钥签名。', prs: [35, 39, 40] },
      { type: 'fixed', area: 'runtime', text: '图片以原生图片块发给 Claude。', prs: [34] },
    ],
  },
  {
    date: '2026-09-17',
    title: '飞书一键创建机器人',
    items: [
      { type: 'new', area: 'feishu', text: '新建 AI 员工时一键创建飞书机器人，不用再去开放平台手动配置。' },
    ],
  },
  {
    date: '2026-09-16',
    version: 'v0.1.0',
    title: 'v0.1.0 首个正式版本',
    items: [
      { type: 'new', area: 'feishu', text: '飞书机器人协作（试用）：群聊里 AI 员工可以找伙伴求助，伙伴在群里回答后原员工继续。' },
      { type: 'new', area: 'console', text: '工作目录管理：在管理台浏览和编辑运行时文件、备份到 Git，换运行时时迁移文件和记忆。' },
      { type: 'fixed', area: 'runtime', text: 'Claude 长会话压缩时不再误触发续聊看门狗。' },
    ],
  },
  {
    date: '2026-09-15',
    title: '节点安装、升级与稳定性',
    items: [
      { type: 'new', area: 'runtime', text: '节点安装链接支持私有 CA 证书，支持原地升级与卸载、失败自动回滚；控制台显示节点并发数。' },
      { type: 'improved', area: 'platform', text: '部署升级与回滚可恢复，网关滚动升级不再卡住，消息投递在失败与未知状态下可重试。' },
      { type: 'fixed', area: 'console', text: '表单校验错误按字段提示、防重复提交、停用或排空节点前确认。' },
      { type: 'fixed', area: 'platform', text: '普通成员看不到通讯录里的手机号、邮箱等详细字段；对话内容默认不进运行时日志。' },
    ],
  },
  {
    date: '2026-09-14',
    title: '第一个公开版本',
    items: [
      { type: 'new', area: 'platform', text: 'CoreMan 首次开源：基于 PostgreSQL 任务总线的 AI 员工平台，Docker Compose 自托管部署。' },
      { type: 'new', area: 'feishu', text: '接入飞书与企业微信：流式回复、图片和文件、引用消息、交互问答卡片与欢迎语。' },
      { type: 'new', area: 'console', text: 'AI 员工管理：提示词、模型、运行时绑定、工作目录、协作者、使用白名单、团队归属、加密凭证与环境变量。' },
      { type: 'new', area: 'runtime', text: 'Runtime Daemon：在 Linux / macOS 上运行 Claude Code 与 Codex，上报健康与额度。' },
      { type: 'new', area: 'skills', text: '技能目录从 Git 插件市场同步，支持环境预设与审批流程。' },
      { type: 'new', area: 'console', text: '定时任务、人工求助、对话记录、使用统计、公告、审计日志；中文 / 日语 / 英语界面。' },
    ],
  },
]

export function combineNotes(automatic: ReleaseDay[]): ReleaseDay[] {
  const days = new Map(MANUAL_NOTES.map(day => [day.date, day]))
  for (const day of automatic) {
    const manual = days.get(day.date)
    if (!manual) {
      days.set(day.date, day)
      continue
    }
    const covered = new Set(manual.items.flatMap(item => item.prs ?? []))
    const extra = day.items.filter(item => item.prs?.some(pr => !covered.has(pr)))
    days.set(day.date, { ...manual, items: [...manual.items, ...extra] })
  }
  return [...days.values()].sort((a, b) => b.date.localeCompare(a.date))
}

export const DAILY_NOTES = generated as ReleaseDay[]
export const RELEASE_NOTES = combineNotes(DAILY_NOTES)
