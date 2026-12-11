# 评测集

`cases.jsonl` 是手写的合成样例（不含真实群消息），按 `config/profile.example.yaml` 的画像标注 `expected_relevant`。
真实接入后，从看板反馈中挑选样例扩充到 50–100 条。

运行（需要在 `.env` 中配置 `DEEPSEEK_API_KEY`）：

```bash
.venv/bin/python -m note_cue.tools.run_eval --profile config/profile.example.yaml
```

输出召回率（相关通知有多少被识别）、准确率（判为相关的有多少真相关）与估算费用。调 prompt 时优先保证召回率。
