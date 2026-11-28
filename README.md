# PERSIST storefront review

读取 `YuwenBu/persist-old-image-materials-perspective-v2`，对每张街景图进行独立、单轮的店名视觉证据判断，导出可用于后续人工标注的 CSV、JSONL 和看图页面。无搜索工具、无历史对话、无二次追问。

## 严格执行协议

- `prompt.txt` 是用户给定的完整英文提示词。程序不拼接、改写、翻译或截断提示词；启动时验证 SHA-256。
- 每次请求恰好两条 message：`system.content` 为原样提示词；唯一一条 `user` message 中只有原样 `event.old_name` 和一张原图。
- 图像直接从固定 Hugging Face commit 的 tar 包取出，不做裁剪、拼接、缩小或 OCR 预处理。以 base64 发送，`detail=high`。
- 默认遍历所选 case 每条轨迹全部 11 帧，每帧各自独立请求；`--frames center` 可只选每轨迹中心帧。轨迹出现阳性也不会跳过其他已选图片。
- 三种状态分开：`positive=1` 阳性，`positive=0` 阴性，`positive` 留空为未请求/出错。请求失败、额度不足、输出格式错误都不伪装成阴性。
- 严格接受 `[不支持]` 或 `[支持][原文]`；保留模型原始响应，不修复模型输出。
- `uid` 同时绑定 HF repo、commit、event 和 image ID，支持同一图片用于不同 POI 判断。

提示词 SHA-256：`c4285fac0c5ec0cdddbb83cc420eba8e35eb18421f476380d4ca3dfaa2cd9ec9`。

## 快速运行

Python 3.10+：

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp config.example.json config.json
export OPENAI_API_KEY='在本机填写密钥，不要提交'

# 只下载 1 个 case；默认取每条轨迹全部 11 帧，不调用模型。
python review.py prepare --max-cases 1 --output runs/demo
# 默认生命周期内最多 3 次调用，串行执行，无自动重试。
python review.py review --config config.json --output runs/demo
```

默认配置为 OpenAI 兼容 Chat Completions、`gpt-4.1`。如果使用其他平台/模型，修改配置中的 `base_url`、`model`；GPT-4.1 已被官方标注 Deprecated，后续可按平台可用型号修改。对于使用不同参数的推理模型，需要确认接口参数，当前配置面向普通视觉 Chat Completions。程序未使用 GPT 进行付费测试。

DeepSeek 测试用 `config.deepseek.example.json`，其视觉型号为 `deepseek-flash`：

```bash
cp config.deepseek.example.json config.deepseek.local.json
export DEEPSEEK_API_KEY='仅在本机填写'
python review.py review --config config.deepseek.local.json --output runs/demo
```

也可在私有配置增加 `"api_key_file": "/absolute/path/to/key.txt"`，支持纯密钥文件或 `Key: ...` 格式。环境变量优先。密钥、私有配置和图片/运行数据均不提交到 Git。

## 预算和恢复

- `max_calls` 默认 3，表示**此 output 目录所有模型/配置累计的请求尝试上限**，不是每次启动 3 次。
- 在发出请求前原子预占一次额度；超时、进程崩溃也算一次，重启不会重复扣费请求。
- 单并发、每张只发一次。401/402/403/429 立即停止；其他失败单独记录，不自动重试。
- 即使更换模型，剩余额度也不会重置。要扩大规模，必须自己显式提高 `max_calls`，并调整 `prepare --max-cases`。本次只授权并执行最多 3 次 DeepSeek 测试。
- `max_tokens` 限制每次输出 token 数，不代表固定人民币上限；实际计费取决于平台。
- 下载中断：`python review.py download --output runs/demo`，会跳过已验证的本地图像。
- 模型中断：重复原来的 `review` 命令。`attempted` 且没有完成时间表示请求可能已发送，程序不会再次发送。
- 同一目录不要同时运行多个下载/导出进程。请求预算在 SQLite 中做原子预占，可防并发超额。

正式规模示例（**不要在未评估预算及磁盘前运行**）：

```bash
python review.py prepare --max-cases 12000 --output runs/full
# 检查 input.jsonl 行数及存储空间，自行决定 max_calls，然后运行 review。
```

默认只读达标 full 批次；加 `--include-partial` 包含不足 5 条轨迹的 case。准备阶段会固定 HF commit；后续新上传的数据不混入此批次。所有下载均按 tar 流读取选中图片，不解压任意路径，但远程 tar 流仍会传输经过的其他成员。大规模准备会占用大量图片存储，请分批。

## 输出与标注

`runs/demo/`：

- `input.jsonl`：每张待判断图片、目标旧店名和定位信息；`source.json` 固定源 commit。
- `review.sqlite`：完整请求尝试账本，包含原样 system prompt、POI name、图像 SHA-256、模型、响应、usage、请求状态。审计记录不复制 base64；通过本地图像哈希复原请求图像。
- `results.csv`：Excel 可打开的 UTF-8 BOM 表格，每图一行，所有阴性和出错均保留。
- `results.jsonl`：字段无损，CSV 中有公式前缀的外部文本会额外加单引号，JSONL 保留原文。
- `attempts.jsonl`：保留不同模型/配置的全部历史尝试；`results.*` 展示每个 uid 最近一次尝试。
- `review.html`：双击打开看图；表中含模型结果和相机 GPS。
- `summary.json`：阳性、阴性、失败、待处理计数。

表格包括 `uid`、`image_id`、`image_url`、`sequence_id`、`offset`、`event_key`、`target_name`、`positive`、`ocr_text`、`image_lat/lon`（原拍摄 GPS）、`poi_lat/lon`（变更 POI GPS）、`captured_at`、`change_time`、HF repo/commit、tar 路径和成员路径。Mapillary 查看链接可能需要登录，但 HF commit + tar member 可唯一定位原图。

人工标注请**复制** `results.csv` 后填写 `human_label`、`human_ocr`、`human_notes`；不要直接改原始导出文件，重新导出会覆盖机器输出。已有 `review.sqlite` 时可随时免费重建导出：

```bash
python review.py export --output runs/demo
python -m unittest -v
```

## 接口文档

- [OpenAI 图片输入与 Chat Completions](https://developers.openai.com/api/docs/guides/images-vision?api-mode=chat)
- [GPT-4.1 模型及可用接口](https://developers.openai.com/api/docs/models/gpt-4.1)
- [DeepSeek Vision](https://api-docs.deepseek.com/guides/vision/)

协议测试验证：提示词字节哈希、单图单店名单轮结构、输出格式、邻帧投影硬过滤、累计调用上限、断点不重复请求、失败不计为阴性。真实模型冒烟结果另外报告；少量冒烟不构成准确率评测。

## 2026-11-28 实测（已停止）

从公开 HF 固定 commit `1018756bbb2ac48905d43ab6d3e31767320f8cbc` 下载首个 case 的 5 条轨迹中心图，最多请求其中 3 张。DeepSeek 共发出 **3 次** 请求：2 次返回 `[不支持]`，1 次在推理阶段耗尽当时的 512 token 限制，保存为 `incomplete_response`，没有重试。累计 usage 为 6,894 token；另 2 张是 pending，不计阴性。重跑同一目录验证未新增调用。新版 DeepSeek 示例上限改为 2,048 token，未再次付费验证。阳性 OCR、阴性、错误和 GPS 导出通过离线测试，不将这 3 次样本解释为模型准确率。
