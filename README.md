# CIE Direct 命令行工具

在终端里操作 [CIE Direct](https://direct.cie.org.uk)：查报考、加减科目、用 Excel 批量上传、维护考生信息、下载 Statement of Entry。适合需要处理大量考生报考的考试中心。

程序直接用 HTTP 访问 CIE Direct，不需要浏览器。这不是 Cambridge 的官方工具，使用时需要你自己的 CIE Direct 账号。

> [!IMPORTANT]
> **免责声明**：本程序只是一个兴趣项目，不保证稳定性与可用性，使用后果自负。最终报考结果与考试相关信息以 CIE Direct 或其他官方渠道为准。
>
> **Disclaimer**: This is a hobby project with no guarantee of stability or availability. Use it at your own risk. For final entry results and exam information, always refer to CIE Direct or other official sources.

![给考生添加一门报考](docs/images/entry.gif)

> 本页截图和动图里的考生、考季编号和 option 都是虚构的。

## 功能

- **按考生报考**：添加、改 option、删除。可以直接选 option，也可以勾选 component，由程序找出对应的 option。
- **按考纲报考**：选好考纲和 option，勾选一批考生一起添加。
- **Excel 批量上传**：和 Direct 上的现有报考对比，列出要新增、修改、删除的数量，确认后执行，最后自动复核。
- **考生信息维护**：新建、修改、从考季中删除考生。
- **Statement of Entry**：按考生下载 PDF，可自动打开或发送到打印机。
- **考季详情**：考生数、报考数和各项截止日期。

## 安装

从 [Releases](https://github.com/CreatechStudio/Advanced-CIE-Direct/releases/latest) 下载对应平台的文件，不需要安装 Python。

| 平台 | 文件 |
| --- | --- |
| macOS（Apple Silicon） | `cie-direct-macos-arm64.tar.gz` |
| Linux（x86_64） | `cie-direct-linux-x86_64.tar.gz` |
| Windows（x86_64） | `cie-direct-windows-x86_64.exe` |

macOS 可以用下面的命令安装到 `~/.local/bin`（Linux 把文件名换成上表中的即可）：

```bash
mkdir -p ~/.local/bin
curl -fL https://github.com/CreatechStudio/Advanced-CIE-Direct/releases/latest/download/cie-direct-macos-arm64.tar.gz | tar -xz -C ~/.local/bin
```

请确认 `~/.local/bin` 在 `PATH` 里。程序更新时会替换自身，所以要放在你有写权限的目录。

程序没有经过 Apple 公证。如果是用浏览器下载的，macOS 可能会拦截，解压后执行一次：

```bash
xattr -d com.apple.quarantine cie-direct
```

Intel Mac 没有现成的程序，请[从源码运行](#从源码运行)。

## 使用

不带参数运行，进入交互界面：

```bash
cie-direct
```

登录后先选考季，再进入主菜单。菜单可以用方向键选择，也可以直接按前面的字母。

![主菜单](docs/images/menu.png)

输入考生时，考号（不用补零）和姓名关键字都可以，并且有自动补全。

![查看考生报考](docs/images/view.png)

### 登录

程序按以下顺序获取账号密码：

1. 1Password CLI（`op`）。读取的条目写在 [`credentials.py`](src/cie_direct/credentials.py) 的 `OP_ITEM_ID` 和 `OP_VAULT` 里，使用自己的条目需要改成自己的值并从源码运行。
2. 环境变量 `CIE_USERNAME` 和 `CIE_PASSWORD`。
3. 在终端里输入。

没有安装 `op` 或读取失败时，会自动用后面的方式。登录后的会话会保存下来供下次使用，失效时自动重新登录。密码不会写入磁盘。

### Excel 批量上传

在主菜单依次选择「报考 → 按考纲报考 → 批量上传 Excel」。

![Excel 批量上传](docs/images/upload.gif)

> [!WARNING]
> 上传会让 Excel 中的考生在所选考纲上的报考**与 Excel 完全一致**。Direct 上有而 Excel 里没有的报考会被**删除**。选择「全部」时，范围还包括 Excel 里没出现、但 Direct 上已有报考的考纲。Excel 里没有的考生不受影响。

程序读取 `.xlsx` 文件的第一个工作表，第一行是表头：

| 列 | 说明 |
| --- | --- |
| `Candidate Number` | 必需，最多 4 位数字，会自动补零 |
| `Candidate Name`、`Sex` | 新建考生时使用 |
| `Day of DOB`、`Month of DOB`、`Year of DOB` | 新建考生时使用，年份可以是两位 |
| `Previous Center Number`、`Previous Candidate Number` | 可选，新建考生时使用 |
| `Syllabus Code 1`、`Option Code 1`、`Syllabus Code 2`、`Option Code 2`…… | 每组一条报考 |

- `Retake? N` 列目前不处理，重考需要到网页上设置。
- 考纲或 option 无效的条目会列出来，由你决定是跳过还是取消。
- Excel 里有、Direct 上没有的考生，可以选择忽略或先创建。

### 子命令

子命令适合一次性操作和脚本。`series_id` 是考季编号，可以用 `cie-direct series` 查到；不填则交互选择。

| 命令 | 作用 |
| --- | --- |
| `cie-direct series [--types GQ\|PQ]` | 列出考季及其详情，默认 `GQ` |
| `cie-direct entries [series_id]` | 下载报考 CSV 并显示汇总 |
| `cie-direct statement [series_id] -c 考号` | 下载 Statement of Entry，可简写为 `soe` |
| `cie-direct login` | 登录并输出诊断信息，包含部分 cookie 和 CSRF token，不要公开分享 |
| `cie-direct update [--check]` | 安装新版本；加 `--check` 只检查 |

例如，查看两名考生的报考，并把 CSV 另存一份：

```bash
cie-direct entries 23290 -c 1001 -c zhang --save entries.csv
```

下载两份 Statement of Entry 到指定目录，不自动打开：

```bash
cie-direct statement 23290 -c 1001 -c 1002 --dir ./soe --no-open
```

`statement` 默认保存到 `~/Downloads`。加 `--print 打印机名` 可以直接打印，仅支持 macOS 和 Linux，打印机名用 `lpstat -p` 查看。完整参数见 `cie-direct <命令> --help`。

### 更新

每次启动时程序会检查新版本，并询问是否更新。也可以手动运行 `cie-direct update`。下载的文件通过 SHA-256 校验后才会替换当前程序。

## 本地文件

会话、考纲缓存和诊断输出保存在系统临时目录下的 `cie-direct/`（macOS 为 `$TMPDIR`，Linux 默认为 `/tmp`，Windows 为 `%TEMP%`）。其中 `session.json` 相当于已登录的凭证，不要分享给别人。删除整个目录即可清除，下次运行时会重新登录。

考纲有变动时，在「报考 → 刷新考纲目录」里重新获取。

## 从源码运行

需要 [uv](https://docs.astral.sh/uv/) 和 Python 3.12 或更高版本：

```bash
git clone https://github.com/CreatechStudio/Advanced-CIE-Direct.git
cd Advanced-CIE-Direct
uv run cie-direct
```

从源码运行时不能自更新，请用 `git pull`。

| 文件（`src/cie_direct/`） | 内容 |
| --- | --- |
| `__init__.py` | 命令行入口和子命令 |
| `tui.py` | 交互界面 |
| `client.py` | CIE Direct 的 HTTP 客户端 |
| `entries.py` | 解析报考 CSV |
| `catalog.py` | 考纲和 option 目录及缓存 |
| `upload.py` | 读取 Excel，计算报考差异 |
| `credentials.py` | 获取账号密码 |
| `updater.py` | 自更新 |
| `paths.py` | 本地文件位置 |

## 发布新版本

1. 修改 `pyproject.toml` 里的 `version`，运行 `uv lock` 并提交。
2. 推送同名标签，例如版本 `0.1.2` 对应 `v0.1.2`。

GitHub Actions 会构建三个平台的程序并创建 Release。标签和 `version` 不一致时构建会失败。只想测试构建时，可以在 Actions 页面手动运行 `build`。
