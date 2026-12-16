# AI 智能招聘流程管理系统（ATS）

基于招聘状态机 + RAG 规则检索 + 7 节点 Workflow 的智能招聘辅助系统。AI 只给建议、不写库，录用/淘汰必须人工二次确认。

## 结构

- `code/` —— 后端服务（Python 标准库 HTTP 服务）与前端页面
  - `server.py` —— 状态机、权限、AI 工作流、并发一致性、运维指标
  - `web/index.html` —— 单页前端
  - `tests/` —— 接口与并发测试
  - `config.example.json` —— 配置样例（apiKey 留空，需自行填写）
- `docs/` —— 使用与部署说明
- `static-demo/` —— 纯前端静态演示（无需后端，可直接打开）

## 启动

```bash
cd code
# 复制配置样例并填入自己的模型密钥（不要把真实密钥提交到仓库）
cp config.example.json config.json
python server.py
```

无密钥时自动降级为本地规则建议，业务仍可人工推进。

## 说明

- 候选人数据均为教学示例，手机号/邮箱已掩码；仓库不含真实个人信息与真实 API Key。
