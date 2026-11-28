# 测试

```sh
cd backend
python -m pytest tests -q
```

测试使用本地 SQLite 文件（`tests/.tmp/evidence.db`），无需 Docker、MySQL 或 Redis。
覆盖：规范 JSON 分段重建与校验码复算、逐段原始顺序、中断续跑复用完好段、
损坏段就地重算、并发执行分段隔离、缺段阻断签署与下载、篡改段拒绝、
旧版整份证据照常打开，以及大档（>3 MiB、上千段）低内存生成。
