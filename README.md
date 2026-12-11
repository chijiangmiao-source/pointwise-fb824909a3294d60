# inkcard —— 墨区曲线闪存卡库

印刷机供墨卡的磨损均衡日志结构存储。96 个墨区，每区一条 512 字节曲线
（256 档小端无符号 16 位密度），卡为 16 块 × 8 页 × 544 字节。

## 接口

```python
import inkcard

card = inkcard.open("shift.card")        # 新卡或接着使用原卡
card.calibrate(i, curve)                  # 保存墨区 i 的曲线，返回 None
card.mix(ids, t)                          # 按清单顺序返回配墨结果
card.read(b, p)                           # 原始 NAND：读整页
card.program(b, p, data)                  # 写全 FF 空页（544 字节）
card.erase(b)                             # 擦除整块
card.wear(b)                              # 该块累计受理擦除次数
```

`mix(ids, t)` 各项取自调用期间同一时点快照：

- 已校正区：`(原曲线 bytes, 首个密度 >= t 的档号)`，无达标档时档号为 `None`
- 未校正区：整项为 `None`
- 清单可含重复区号；空清单返回空列表

区号 `0..95`、阈值 `0..65535`、曲线必须为 512 字节 `bytes`/`bytearray`，
否则抛 `ValueError`，且原曲线保持有效。

## 可靠性设计

- **日志结构存储**：每次校正写新页并递增全局序号，旧页标记失效，
  从不在原页改写。冷开扫描全部页，按 `(区, 最大序号)` 恢复最新曲线。
- **原子持久**：每页一次 `program` 后 `fsync`。崩溃后末次校正要么
  整条可见、要么整条缺席，不会出现半截映射。
- **磨损均衡**：热写集中在日志块（回收高效），每 8 次普通回收做一次
  冷交换，把最冷块拉入循环。全班次 96 冷写 + 1024 热区连续写后，
  单块最大擦除约 10~12 次，低于 16 次上限。
- **第 17 次擦除拒绝**：受理即扣额，达到 16 次后的请求抛
  `CardEndOfLife`，不扣额、不破坏数据。

## 故障模型（文件卡）

`inkcard.card.FileCard` 在单文件上模拟 NAND，并提供故障注入：

- `arm_pause()`：下一次 `erase` 清空前四页并持久化后抛
  `HalfErasePaused`，只阻塞该块；其他块的校正/配墨照常进行。
  `resume()` 完成后四页擦除并放行。
- `arm_force_stop()`：下一次 `erase` 完成前四页清空后持久化半擦状态
  并抛 `ForcedStop`。已扣额度照计，冷开后前四页可重新编程、
  后四页保留原内容，可续完本班剩余校正。

## 运行

```bash
python3 -I verify.py          # 全部回归（失败非零退出）
python3 -m inkcard_demo       # 文件卡上实做半擦暂停、并行校正、强停
```

## 目录

```
inkcard/            库包
  constants.py      物理/业务常量
  card.py           文件卡（NAND 语义、磨损计数、故障注入）
  ftl.py            日志结构 FTL（磨损均衡、崩溃恢复、业务接口）
inkcard_demo/       python3 -m inkcard_demo 演示
tests/              冒烟、故障并发、边界测试
verify.py           统一核验入口
```
