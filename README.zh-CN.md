# Microstructure 开源版

这个版本公开行情采集、校验、落盘、恢复、回放和研究接口；不包含私人策略、
研究组合、调参结果、模型权重或真实研究数据。完整接口与操作说明见 [README](README.md)。

## 第一次使用

安装 Python 3.11+、Node.js **22.23.2** 和 npm，在仓库根目录创建并激活虚拟环境：

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.lock.txt
python -m pip install -e "./backtest[dev]"
npm.cmd ci --prefix runtime
npm.cmd ci --prefix workstation
npm.cmd run build --prefix runtime
npm.cmd run build --prefix workstation
python demo.py --output ../microstructure-demo
```

输出目录必须是新目录。这个示例不联网，实际执行合成行情校验、Parquet 落盘、
重复写入检查、快照验证和按可用时间回放，最后生成 report.json。

因子与回测示例也可以独立运行：

```powershell
python -m backtest.factors.example --output ../microstructure-factor-demo
python -m backtest.replay.example --output ../microstructure-backtest-demo
```

完整离线工作流包含数据校验、因果回放、四种教学策略、费用核算、指标和只读 Dashboard：

```powershell
python -m examples.workflow --output ../offline-workflow
node dashboard/research-server.mjs --research-root ../offline-workflow
python -m examples.gap_research --output ../gap-workflow
python -m examples.safety_boundaries
```

所有结果均为合成演示。成交模型不支持真实深度、排队、成交量约束或市场冲击。
严格认证与允许断点的探索性读取有不同证据等级，探索性数据不能获得严格认证。
参阅[平台指南](docs/PLATFORM_GUIDE.md)、[能力矩阵](docs/CAPABILITY_MATRIX.md)、
[差异报告](docs/PARITY_REPORT.md)和[验证记录](docs/VERIFICATION.md)。

## 采集真实公开盘口

```powershell
python configure.py --profile l2 --data-root ../microstructure-data --output local/l2.json
node runtime/node_modules/tsx/dist/cli.mjs runtime/src/cli.ts l2-capture --config local/l2.json --run-id first-l2-001 --venue okx --symbol BTCUSDT --duration-ms 60000
```

这一步会联网并写入真实公开行情。每次使用新 run-id，数据目录与源码分开。
管线带持久化队列、检查点和压实机制；退出码 2 表示未报告 FAIL，但仍需查看
readiness_result，不能仅凭退出码认定数据已经通过研究认证。

Trade 多交易所采集命令见英文 README。生成配置不会启动采集，也不会降低原有
磁盘空间、队列和完整性保护。数据清理不会补造缺失的交易或订单簿事件。

## 检查安装是否完整

```powershell
python check.py --temp-root E:/ms-test
```

把 E:/ms-test 换成自己的短路径临时目录。这个命令不连接交易所，执行源码构建、
示例、数据回放和采集运行时测试。加 --full 可以运行额外的完整 Python 研究回归。
Windows 不支持的 Linux 信号测试会明确跳过。

本版本提供研究与模拟基础设施，不提供实盘下单；短时公开网络测试不能证明长期
运行认证或策略盈利。旧版公开仓库历史保留在 Git 中。
