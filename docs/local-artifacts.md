# 原生生图入库与精确交付

模型按它支持的比例/清晰度出图；明确要求 256×256 JPG、1372×560 PNG 等交付规格时，对原图做本地裁切或留边。不会再次调用模型，原图保留。

## 显式登记原生产物

```bash
python3 scripts/local_image_gen.py ingest /absolute/path/native-image.png \
  --source-tool codex.image_gen --model-requested user-requested-model \
  --out-dir /absolute/path/asset-store
```

只读取指定的 PNG/JPEG/WebP，不扫描历史会话，不检查或刷新登录。文件复制到 `<asset-store>/images/`，按内容摘要去重；相同文件重复登记返回原记录，保留首次来源说明。扩展名由实际文件头决定。回执记录真实像素/MIME、SHA-256、`artifact_kind=ingest` 和 `model_calls=0`。用户提供的模型名称只记 `model_requested`，`model_reported=null`、`model_evidence=unknown`。入库只做有界文件头校验（`validation_level=header`），不冒充完整解码验收。

## 精确尺寸和格式

核心 CLI/入库仍只依赖 Python 3.9+ 标准库。精确导出是可选功能；在运行 CLI 的 Python 3.10+ 环境安装一次：

```bash
python3 -m pip install -r requirements-artifacts.txt
python3 scripts/local_image_gen.py export /absolute/path/original.png \
  -o /absolute/path/avatar.jpg --width 256 --height 256 --format jpeg --fit contain
python3 scripts/local_image_gen.py export /absolute/path/original.png \
  -o /absolute/path/banner.png --width 1372 --height 560 --format png \
  --fit cover --focus-x 0.5 --focus-y 0.35
```

- `contain` 完整保留画面，空余部分留边；`cover` 填满尺寸并裁切。均保持比例。
- 焦点 0–1 控制裁切或留边位置。背景为 `transparent` 或 `#RRGGBB`；PNG/WebP 可保留透明，JPEG 的透明背景输出白底。
- 已存在的输出自动使用 `-v2` 等版本名。只有显式 `--overwrite` 才覆盖目标，始终拒绝覆盖原图或用回执替换原图。扩展名必须与格式一致。
- 导出移除原图 EXIF/GPS/文本元数据，生成单独派生回执（`derived_from`、处理参数、真实像素/MIME/摘要、`model_calls=0`）。
- 单文件最多 40 MiB、单边最多 16384 像素、总像素最多 4000 万。不接收动画。只解码 PNG/JPEG/WebP，最多同时处理两份导出。
- 图和 JSON 分别原子替换；常规写入失败恢复旧文件。断电/强杀仍可能留下缺回执的图片，应保留检查，不能把这种状态当作完整登记。

缺 Pillow 时返回 `OPTIONAL_DEPENDENCY_MISSING` 和安装指引，不自动安装。原图下载和入库不依赖它。

Studio 导出页的原图直接下载；自定义尺寸走同一套本地处理。`POST /api/export` 只接受素材库 ID，不接受任意本机文件路径，成功后派生图也能在素材库找回。

版本范围依据：[Pillow 官方 Python 兼容表](https://pillow.readthedocs.io/en/stable/installation/python-support.html)。可选依赖范围包含 [12.2 安全修复](https://github.com/python-pillow/Pillow/security/advisories/GHSA-whj4-6x5x-4v2j)，同时限制可用解码器。
