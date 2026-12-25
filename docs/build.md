# PaperCrow · 本地构建

[回到书架](../README.md) · [下载安装包](https://github.com/SekiroYoumu/PaperCrow/releases/latest) · [安装图解](../START_HERE.md)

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

原创代码、文档及图标采用 [PolyForm Noncommercial 1.0.0](../LICENSE)。商业使用请另行获得许可。[第三方组件](../THIRD_PARTY.md) 保留各自许可。
