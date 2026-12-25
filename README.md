# PaperCrow · 纸鸦

把 Zotero 里正在读的论文，递给身边的科研 Agent。下次打开这篇文章，还能看到当时的问题、结论和原文页码。

**[下载 PaperCrow 0.6.0 · Windows x64](https://github.com/SekiroYoumu/PaperCrow/releases/download/v0.6.0/PaperCrow-0.6.0.9-win64.xpi)**　·　[安装图解](START_HERE.md)　·　[设置与授权](docs/options.md)　·　[给 Agent 的一页纸](docs/agent.md)　·　[MCP 用法](USAGE.md)

![Zotero 中的纸鸦侧栏，使用虚构论文演示](assets/zotero-release.png)

## 从一篇熟悉的论文开始

1. 在 **Zotero 10 → 工具 → 插件** 点齿轮，选择「从文件安装插件」，选中下载的 `.xpi`。Windows 64 位安装包已带本机组件。
2. 点「开始使用」，选一篇带 PDF 的个人文献。点右侧乌鸦图标看摘录，点页码回到论文。默认本机阅读可以直接用。
3. 到 **设置 → PaperCrow → Agent 连接**，选择客户端和项目，勾选查阅范围。支持 Codex、Claude Code、Claude Desktop、VS Code 及其他本机 stdio MCP 客户端。保持 Zotero 开着，刷新客户端的 MCP 连接。

试着问它一句。

> 这两组样品的测试温度一样吗？把转速、温度和扭矩放在一起，带我回到原文。

想继续讨论另一篇，可以右键文献选择「把这篇文献叼给活跃的 Agent」。想留下一句话，可以告诉它「把这个问题和证据记在这篇论文的共读记录里」。

## 阅读与授权

- **解析与阅读**　从本机提取文字起步。遇到扫描件和复杂表格，可以配置 MinerU。要生成 AI 卡片，可以选择 DeepSeek Flash 或 OpenAI 兼容接口。上传所选完整 PDF、发送选段建卡各有独立的「始终允许」选项，默认关闭。密钥保存在 Windows 凭据管理器。
- **本地目录**　按分类和处理状态找论文。展开附件翻首页，核对正文、补充材料和译本。
- **Agent 连接**　不同连接复用通用卡片，项目短笺分开保存。按连接管理委托阅读、联网和写入权限。同一连接下所有对话共用授权。Agent 可将查到的材料交给其自身的服务，接入前请核对客户端的数据使用方式。
- **高级**　调整阅读字符上限、超时时间和学校 OpenURL。云解析和阅读模型可能按服务商规则计费。

本版在 Windows x64 和 Zotero 10 上试用。请从 [Releases](https://github.com/SekiroYoumu/PaperCrow/releases) 手动安装新版。模型从选段提炼结论，图号和实验条件应回到原文核对。

## 本地构建

在 Windows x64 使用 Python 3.12、uv 和系统 .NET Framework 4.x 编译器。以下 PowerShell 命令从干净的项目目录执行。构建器会校验嵌入式 Python 和 WebView2 SDK 的摘要。

```powershell
uv venv --python 3.12
uv pip install -e ".[test]"
$cache = ".local\seventh"
New-Item -ItemType Directory -Path $cache -Force
.\.venv\Scripts\python.exe -m pytest -q --basetemp ".local\pytest-$([guid]::NewGuid())"
Invoke-WebRequest -Uri "https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip" -OutFile "$cache\python.zip"
uv pip install --python .\.venv\Scripts\python.exe --no-deps --target "$cache\deps-pdfium" -r bench/windows-runtime.txt
.\.venv\Scripts\python.exe -m bench.build_library
.\.venv\Scripts\python.exe -m bench.xpi --runtime
```

生成的插件在 `dist` 目录。公开测试使用虚构论文和模拟服务。

## 许可

原创代码、文档及图标采用 [PolyForm Noncommercial 1.0.0](LICENSE)。商业使用请另行获得许可。[第三方组件](THIRD_PARTY.md) 保留各自许可。

*Send the crows. Keep thinking.*
