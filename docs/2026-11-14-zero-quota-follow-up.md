# 零额度续办验收

2026-11-14。用户问“还有待办吗？还能继续吗？”后，继续补齐回执持久化、实际前端改稿链路与固定候选包准备。新增真实模型调用0次，未提交/推送/公开发布，也未切换全局入口路径。

## 已修复与验证

- 回执写入及普通/裁剪素材读取共用明确空值规则：四个引用数组可持久清空，edit_base/model_reported显式null可清旧值；缺字段的旧调用保持兼容，裁剪图不会从父回执复活旧引用或模型。
- 解压目录不借用父Git仓库身份；有.git文件的linked worktree仍能正确识别。
- 新增两条真实production client→本地fixture API浏览器用例：两轮profile=edit、parent/参考角色/落盘回执、刷新与服务重启、从头重做去底图、风格图保留与显式删除不复活、641×853 PNG文件与重启后素材库找回。外网请求为零；owned测试子进程有超时强制回收与错误证据保存。
- 新scripts/build_local_candidate.py提供当前白名单运行/技能文件的可复现ZIP、逐文件摘要、source dirty身份与严格验包；不安装/发布。用法见[本地候选包](local-candidate.md)。

完整Python3.13 495/495；Python3.9无第三方包483通过/12可选Pillow跳过；Node84/84；新浏览器2/2；打包16/16。独立代码、Python、TypeScript与安全复核通过。客户端未改，使用前次已验收production bundle。

候选ID：6aa647d9540ec64030cc02748f91e971f61f7bc447d2d7fa1a873e1a363a4302；ZIP SHA256：9f4e1f9c84dc260763581edc53cbc5655c3598cd5096dc68a66a97c0a3c75f5a。30个payload文件加manifest，2,079,415字节。仓外含空格解压、父Git隔离、CLI/doctor/selfverify/Python3.9 models、真实fixture API/静态资源/素材库/精确导出/重复ingest/退出均通过，全部payload字节不变；同源重建字节一致。

候选完整性不是数字签名。来源是prototype/studio@50e4611的dirty工作树；全局仍指向活跃开发checkout，候选尚未安装。候选不含真实env/auth、Git、node_modules或用户素材，仅带已跟踪.env.example占位模板。

本线内部附件在versions/studio/analysis/2026-11-14-follow-up/；固定包在versions/studio/deliveries/2026-11-14/。人物/中文字/其他provider/多轮改图的真实质量、平台设备读屏、开发node_modules与lockfile对齐、固定版本正式交付仍待后续。11月13日4次Grok真实验收口径保持，不能用本轮fixture冒充新增真实模型证据。
