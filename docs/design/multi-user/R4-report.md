# R4 报告：发布清单与签名校验库

日期：2026-12-22。依据 `CONTRACT-P4.md`。未执行写 git 的命令。

## 做了什么

- `src/note_cue_release/{__init__,consts,errors,manifest,signature}.py`：清单解析与输出、镜像引用、`ssh-keygen -Y` 签名与验签、先验签后解析的 `load_verified_manifest`。函数签名与「接口登记」一致，只用标准库。
- `tests/release/`：`conftest.py`、`test_manifest.py`、`test_signature.py`、`test_package.py`。密钥对在临时目录里生成，签名用真的 `ssh-keygen`；只有工具缺失、超时、异常退出、超长输入用替身脚本。

## 测试结果

| 环境 | 命令 | 结果 |
|---|---|---|
| Python 3.12.13，OpenSSH 10.5（本机 macOS） | `PYTHONPATH=src pytest -q tests/release --confcutdir=tests/release` | 402 passed |
| Python 3.12.13，加载根 `conftest.py` | `pytest -q tests/release` | 402 passed |
| Python 3.10.22，OpenSSH 9.2（`python:3.10-bookworm` 临时容器，只装 pytest） | `python -m pytest -q tests/release --confcutdir=tests/release` | 402 passed，2 warnings |

3.10 的两条警告是 `pyproject.toml` 里的 `asyncio_*` 选项在没装 pytest-asyncio 时不被识别，不影响结果。`ruff check` 与 `ruff format --check` 对这两个目录通过。

验收清单逐条对应：

| 验收项 | 测试 |
|---|---|
| 示例往返、输出稳定 | `test_example_is_parsed`、`test_round_trip_and_stable_output` |
| 每个字段缺失、多余、重复、类型错、越界 | `test_missing_field_*`、`test_unknown_field_*`、`test_duplicate_field_*`、`test_wrong_type_*`、`test_digits_as_text_*`、`test_number_in_text_field_*`、`test_out_of_range_value_*`；嵌套的每一层都测 |
| 三个序号的关系 | `test_sequence_relations` |
| 超长输入 | `test_size_limit_counts_every_byte`、`test_oversized_input_never_reaches_the_tool` |
| 改一个字节、换命名空间、换密钥、换身份、空签名 | `test_changed_byte_*`、`test_other_namespace_*`、`test_other_key_*`、`test_other_identity_*`、`test_malformed_signature_*` |
| 工具缺失、超时 | `test_missing_tool_is_not_a_pass`、`test_timeout_is_not_a_pass` |
| 新旧密钥并存 | `test_both_keys_pass_during_rotation` |
| 签名不对时不解析 | `test_unverified_content_is_never_parsed` |
| 只用标准库 | `test_package_imports_only_the_standard_library` |

## 没验证的

- OpenSSH 8.1 到 9.1，以及 8.1 以前的真实版本。按设计，旧版不认识 `-Y` 会以 1 退出并抛 `SignatureToolError`，这里只用替身脚本测过退出码 1。
- PostgreSQL 没有跑：这个包不访问数据库。
- 没有跑前台全量测试：没有改动任何已有文件。
- GitHub Actions 上的 3.10 任务没有跑。

## 契约没写、由我定的细节

1. `notes` 可以为空；除换行与制表符外的控制字符（包括 `\r`）一律拒绝，因为说明会显示在终端里。
2. `image_reference` 遇到不认识的镜像名、架构或不合格的前缀时抛 `ValueError`，不抛 `ManifestError`：这是调用参数或本机配置的问题，不是清单的问题。前缀只收小写，不带协议头，末尾不带斜杠，不超过 255 字符。
3. `ReleaseManifest.created_at` 是带 UTC 时区的 `datetime`；`images`、`files` 是只读映射。
4. `dump_manifest` 输出前会重新解析一遍，内容不合格就抛 `ManifestError`。
5. `ssh-keygen` 退出码 255 抛 `SignatureError`，其他非零或被信号终止抛 `SignatureToolError`。两者互不继承，调用方要都拦，可以直接拦 `ReleaseError`。
6. 验签的原文上限是 `MAX_MANIFEST_BYTES`，签名函数同样受限，所以它们只适合签清单，不能拿来签发布包。
7. `consts.py` 比契约多 `MAX_SEQUENCE`、`BUNDLE_FILE_NAME`、`INSTALL_SCRIPT_FILE_NAME`、`MAX_FILE_BYTES`、`MAX_IMAGE_PREFIX_LENGTH`。

## 需要 G4 配合

- `ci.yml` 的 3.10 任务：项目要求 3.12，不能 `pip install -e .`，只装 `pytest`，再运行 `PYTHONPATH=src python -m pytest -q tests/release --confcutdir=tests/release`。runner 上要有 `ssh-keygen`。
- `pyproject.toml` 的包列表加 `src/note_cue_release`。本机的可编辑安装指向整个 `src`，不加也能导入，所以本机测试发现不了漏加。
- ruff 的 `target-version` 是 `py312`，会建议改用 3.11 以后的写法（如 `datetime.UTC`）。`manifest.py` 与 `test_manifest.py` 各有一处用 `noqa: UP017` 标明；以后改这个包时不要接受这类自动修复，3.10 任务会拦住漏网的。

## 留给后续会话

- **H4**：hub 镜像第二段要验签，需要装 `openssh-client`；slim 类镜像默认没有 `ssh-keygen`。
- **N4**：`SignatureToolError` 不等于签名不对，不宜报成 `SIGNATURE_INVALID`。防降级（`sequence` 与 `highest_sequence`、`min_sequence` 的比较）不在这个包里，由更新程序做。
- **P4**：更新说明若来自网页输入框，写进清单前先把 `\r\n` 换成 `\n`。签名私钥不能带口令，带口令会直接失败，不会停下来等输入。
- 本机留下了拉取的 `python:3.10-bookworm` 镜像，G4 可以用它验证 3.10 任务；临时容器已删除。
