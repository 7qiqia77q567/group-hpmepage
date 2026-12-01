# 第 7 组 · 工程作品集

> 现代软件工程课程设计 · 2026 秋季学期
> 熊泰彧 2024141460284 · 李燃 2024141460303

本仓库同时是小组主页与两件作品的在线发布点，由 GitHub Pages 托管：

**主页地址：** https://7qiqia77q567.github.io/group-hpmepage/

## 目录

| 路径 | 说明 |
| --- | --- |
| `index.html` | 小组主页：项目展示、成员介绍、分工、技术栈、工程过程、截图画廊 |
| `Arithmetic_problem.html` | 算术大冒险（网页版）：学生 / 家长登录、闯关 + 日常双模式、家长自定义奖励，单文件零依赖 |
| `code_statistic.py` | CodeLens 多语言代码度量系统（Python 3.9 + PyQt6），15 种语言、词法级统计 |
| `code_statistic.spec` | PyInstaller 打包配置 |
| `assets/` | 主页使用的界面截图（已压缩） |

## 本地运行

### 网页版算术游戏

直接双击 `Arithmetic_problem.html` 即可（不依赖任何 CDN 与在线字体）。

### 代码度量系统

```bash
pip install PyQt6
python code_statistic.py            # 图形界面
python code_statistic.py --cli <目录或zip>   # 命令行统计
```

打包为 exe：

```bash
pyinstaller code_statistic.spec --noconfirm
# 产物：dist/code_statistic/code_statistic.exe
```

## 数据与隐私

网页游戏的账号、金币、关卡进度只保存在浏览器 `localStorage`（键名前缀 `codekids_math_`），不会上传到任何服务器；密码在本地只保存加盐哈希。

## 版本

- v2.0（期末）：统计引擎重写为词法状态机（15 种语言 / 18 份语料对拍 / 与 CPython `tokenize` 99.9998% 一致）；游戏改为闯关 + 日常双模式并加入家长中心；主页重做。
- v1.0（中期）：5 种语言 + 环形图；算术游戏三档难度 + 金币兑换券。
