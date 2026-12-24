# 电脑管家（可选）集合

一个用 Python 标准库写的本地网页面板，搭配微信桥接使用：看服务/端口、磁盘空间、项目追踪、链接入库 Obsidian、管理各家大模型 API 密钥、看完整对话存档（带分页/跳页）。

## 启动

1. 需要 Python 3.10+（纯标准库，无第三方依赖）。
2. 双击 `start.cmd` 或运行 `launch.ps1`，会自动打开 `http://127.0.0.1:18765/login.html`。
3. **首次使用请先设置登录密码**：生成 `auth.json` 放在 `~/.wechat-claude-code/dashboard/auth.json`：
   ```json
   {"salt": "<base64 16字节随机盐>", "digest": "<pbkdf2_hmac sha256 240000 次, 32字节, base64>", "iterations": 240000}
   ```
   改密码很简单：用 Python 重新生成 salt/digest 覆盖即可（登录页密码校验就是拿输入密码做同样的 pbkdf2 比对 digest）。
4. 把 `model-providers.example.json` 复制为 `~/.wechat-claude-code/model-providers.json` 并按需改。

## 文件说明

- `server.py`：面板后端（只读采集 + 少量写操作，全部接口需登录 cookie）
- `index.html`：单页前端（左侧导航、可自定义隐藏/排序的板块、完整对话存档分页支持首页/末页/输入页码跳转）
- `login.html`：登录页
- `launch.ps1` / `start.cmd`：启动脚本

## 注意

- 密钥只保存在本机 `~/.wechat-claude-code/model-providers.json`，页面只显示打码后的值。
- `server.py` 里 `//api/links/ingest` 等卡片会往 `~/.wechat-claude-code/inbox/` 写 dashboard task JSON，由微信桥接读取执行；不用桥接时这些卡片不会工作，其余功能正常。
- 面板默认端口 18765（Windows 保留端口段避让）。
