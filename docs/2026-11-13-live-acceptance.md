# 真实验收与本机入口升级

2026-11-13。用户于20:29接受“最多4次真实图像尝试，验收通过后升级本机入口”的增补范围。本轮限定验收通过；仍未 commit/push/merge/tag 或公开发布。

- 同 canonical OUTPUTS 只允许一个 Studio writer，跨端口/路径别名仍互斥；不同库可并行。正常关停先等待HTTP与后台任务结束；SIGINT打断而无法证明收尾时，保留原始锁FD至实际进程退出。原退出后旧任务仍写入的复现已独立关闭。
- Python 3.13 完整473/473；Python 3.9 `-S` 461通过、12可选Pillow项跳过；Node84/84。锁专项28/28，包括真实子进程和精确SIGINT。Python/代码独立复核通过；Windows仍仅stub。
- 真实Studio API→CLI→Grok subscription：3候选+1单参考改图，4/4成功，都是1024×1024 JPEG；同键重放和服务重启后再重放均返回原批/原图，账本仍4次。没有文本模型调用或供应商切备。
- 请求grok-imagine-image-2.0、medium/1k/1:1；响应没有模型字段，所以model_reported=null、model_evidence=unknown。画质观察不当作模型身份认证。
- 真实改图再经本地export得到256×256 JPEG与1372×560透明留边PNG，原图摘要不变、model_calls=0；不是模型原生透明。
- PATH实际命中CLI和11处harness skill入口已统一到当前验收checkout。版本仍0.1.5，channel=prototype/studio、dirty=true；client摘要为6aef2fe7808e8795555f888dd43f4b77331f5366478a67d4f95542ac766e0e0a，与前轮已验收浏览器构建一致。

本机恢复备份：`~/.local/state/local-image-gen-upgrades/20261113T125347Z/`，只含旧wrapper、原链接目标与清单，不含凭据。旧`~/.local/share/local-image-gen`及其HEAD/4项WIP状态保留。本次迁移仅原子更新CLI wrapper、中心skill链接和Claude直链，没有覆盖旧checkout或真实素材。

真实模型通过API驱动，未再将真实调用接入浏览器自动化；本例改图job从产品稿复制，沿用profile=product，因此只证明实际parent/单reference与编辑输出，edit_base=null，不作为profile=edit多轮继承的真实证明。其余供应商、人物/中文文字、多参考上限、长期稳定性、平台实机和固定版本公开发布仍待后续；目录中的unknown/implementation_only未因单例改为全量已验证。

本线完整内部报告与合成样例：`versions/studio/analysis/2026-11-13-product-review/LIVE_ACCEPTANCE.md`；机器可读结果和源码摘要同目录。零额度预览为http://127.0.0.1:19772/。本地入口指向活跃开发checkout，后续编辑会影响日常入口；固定版本交付仍属于后续范围。
