# 质量定义、依赖对齐与刷新恢复验收

2026-11-14 03:46继续后的增补。产品生图/看图/改写新增调用均0；未commit/push/tag/公开发布，未切换全局入口路径。

- 六案质量定义已准备，见[评估说明](image-quality-evaluation.md)：18维/90锚点与空结果模板。尚未补输入或打分，真实质量分母0；多页保持deferred，不把单测或历史蓝杯smoke当golden。
- 开发node_modules按既有lockfile对齐Vite6.4.3→6.4.6，package与lock字节未变，npm ls无问题、此次audit0项；旧缓存保留私有临时恢复点。首次重建与旧验收client完全相同。
- 新依赖浏览器复验发现真实旧完成回放竞态：reload后的library响应会清空用户新instruction及session。已用真实fixture API gate固定红→绿，修复已交付回放、迟到切作品、尚未交付恢复及新retry的交付分类。
- 相邻父版本链恢复、旧失败覆盖新提交和取消批次整库缓存残留已一并修复。四个源文件为App.jsx、studio-state.js、workflow-contract.test.mjs、revision-lineage.spec.mjs；poll hook、Python runtime和API没有修改。

最终Node88/88、Sites5/5，正式生产client真实API fixture浏览器2/2（30.0s）。代码/TypeScript独立复核通过。Python运行源码未改，完整495/495是前轮证据，本轮未重跑；新候选已独立验证Python3.9模型目录和3.13实际fixture API/精确PNG导出/ingest。

客户端为index-C8BdHnM4.js与index-BuGJMOlT.css，组合SHA256 3ca286607c5ef575bdb87d922865a182f4eda82eaf098d87ec4380b909cda6c1。旧client保留后提升，当前无源码Studio进程被停止。全局CLI doctor及新候选client身份一致。

新候选ID 74ca33f1bf0703b101521fcbf2843e99c725ee92d893ff5bd6d3f23d5edf95ab；ZIP SHA256 47a2e71a251756c7fd3409182c0605d25fed257cee71a4ebd5906fe4ed169f80。30payload+manifest，2,081,346字节。重复构建字节相同；仓外含空格/父Git环境解压、自验、静态资源、CLI/doctor/fixture/素材库/641×853PNG/去重/退出与payload不变均通过。旧6aa647d9540e包保留上一轮快照，不含本次恢复修复。候选未安装，完整性不是签名。

内部完整证据在本线analysis/2026-11-14-quality-dependencies/；新包在deliveries/2026-11-14/。人物/中文字/其他provider/多轮视觉质量、平台设备读屏、固定候选安装及配置迁移/正式源码交付仍待后续。
