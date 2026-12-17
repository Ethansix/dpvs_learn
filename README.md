# DPVS 源码精读与多租户 VXLAN 开发手册

面向沙箱网关项目的 DPVS 学习工程。成品是单文件 HTML 手册：
[outputs/DPVS-VXLAN.html](outputs/DPVS-VXLAN.html)

- 仓库地址：`git@github.com:Ethansix/dpvs_learn.git`

- 基线：`iqiyi/dpvs v1.10.2`，提交 `4582d20dc6cc16ab123c3b72e245e3ec9a47965b`
- 24 章：源码精读、VXLAN 多租户设计提案、沙箱网关实战、FullNAT 全流程
- 配套实验：`outputs/gateway_lab.py`、`outputs/vtep_lab.py` 与 3 个合成 pcap
- 手册内嵌 318 个 DPVS 源文件，支持离线源码浏览器

## 目录结构

| 路径 | 用途 |
|---|---|
| `outputs/` | 最终交付：HTML/Markdown 手册、教学脚本、pcap |
| `work/*.md` | 各章 Markdown 源稿 |
| `work/build.py` | 生成 `outputs/DPVS-VXLAN.html` 和 `outputs/DPVS-VXLAN.md` |
| `work/book.htm` | HTML 模板与交互脚本 |
| `work/integrate.py`、`work/expand.py` | 生成过程的补丁脚本（只执行过一次，不必重复执行） |
| `work/check.cjs` | 无头浏览器校验页面与交互 |
| `work/dpvs/` | 上游 DPVS 源码，以 Git 子模块固定到上述提交 |
| `work/lib/` | 本机离线安装的 Markdown 库，不入库，见 `requirements.txt` |

## 环境与初始化

- Python 3.10+
- Node.js 与 Playwright（仅运行 `check.cjs` 时需要；脚本使用本机 Chrome）
- 首次克隆后拉取上游源码：

```powershell
git clone --recurse-submodules git@github.com:Ethansix/dpvs_learn.git
# 或已有克隆：
git submodule update --init --recursive
pip install -r requirements.txt
```

## 在另一台电脑继续

```powershell
git clone --recurse-submodules git@github.com:Ethansix/dpvs_learn.git
cd dpvs_learn
pip install -r requirements.txt
# 每次开工前先同步：
git pull --recurse-submodules

# 改稿后在本机重建并校验，再推回：
python work/build.py
node work/check.cjs
git add -A
git commit -m "docs: 更新手册"
git push
```

若另一台电脑尚未配置 SSH，需先把自己的 SSH 公钥添加到 GitHub，再用上面的 `git@github.com:...` 地址克隆。

## 构建与校验

在仓库根目录执行：

```powershell
python work/build.py
node work/check.cjs
```

`build.py` 会检查 `work/dpvs` 的 HEAD 是否为固定提交；升级 DPVS 版本时必须同时复核这一断言与手册内容。

## Git 约定

- `main` 分支保存源稿、构建脚本和已发布的 `outputs/` 制品；改稿后重建并一起提交。
- `work/dpvs` 是子模块，只记录上游提交指针，不直接提交上游源码。
- 若开始二次开发 DPVS，请 fork 上游仓库，把子模块 URL 改为自己的 fork，再在独立仓库中开发；手册仓库只更新指针。
- `work/lib/`、`__pycache__`、测试截图、`work/preview.html` 由 `.gitignore` 排除。
- 当前未使用 Git LFS。若日后加入大量抓包或大文件，再考虑启用。
