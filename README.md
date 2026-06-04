# AWS Local Price Analyzer

本工具用于获取并更新 AWS 官方公开价格表，并基于本地扫描到的 AWS 资源 JSON 做月度费用估算。

特点：

- 价格表获取和本地分析使用 Python 3 标准库。
- AWS 资源扫描使用 `boto3`。
- 价格表缓存在本地 `.aws-price-cache/`，默认 24 小时内不重复下载。
- AWS 资源扫描结果按服务和区域分片缓存；首次全量扫描后默认复用 6 小时内的资源缓存。
- 支持按 AWS 服务和区域更新价格表。
- 控制台输出超过 2000 行时，只显示前 100 行。

## 安装

```bash
python3 -m pip install -r requirements.txt
```

`.env` 支持以下字段：

```env
aws_access_key_id=...
aws_secret_access_key=...
aws_session_token=...
aws_region=us-east-1
```

## 使用方式

推荐的一键流程：全账户扫描、区分后付费/预付费、更新价格表、输出支付分析：

```bash
python3 aws_price_tool.py run --output resources.json
```

`run` 默认会维护本地价格库：只补齐缺失或超过 24 小时未更新的价格文件。需要强制刷新价格时使用：

```bash
python3 aws_price_tool.py run --force-price-refresh --output resources.json
```

需要强制重新扫描 AWS 资源时使用：

```bash
python3 aws_price_tool.py run --full-refresh --output resources.json
```

如果某个 AWS 区域网络不稳定，可以跳过该区域：

```bash
python3 aws_price_tool.py run --exclude-region me-south-1 --output resources.json
```

输出包含：

- `full_month_usd`：当前整月开销估算，按资源创建日期和承诺有效期折算。
- `month_to_date_usd`：本月 1 日 00:00 UTC 到当前时刻的已发生估算。
- `today_to_now_usd`：今天 00:00 UTC 到当前时刻的已发生估算。
- `today_projected_usd`：今天 00:00 UTC 到明天 00:00 UTC 的全天预估。
- `postpaid`：后付费资源，按公开 On-Demand 价格估算。
- `prepaid_amortized`：预付费承诺，按预付款有效期摊销加每小时承诺费用估算。

扫描 AWS 资源，并保存成后续价格分析可用的 JSON：

```bash
python3 aws_price_tool.py scan --region us-east-1 --service ec2,ebs,rds --output resources.json
```

扫描资源、更新对应区域价格表，并立即输出费用估算：

```bash
python3 aws_price_tool.py scan --region us-east-1 --service ec2,ebs,rds --update-prices --analyze
```

更新 EC2 在 `us-east-1` 的价格表：

```bash
python3 aws_price_tool.py update --service ec2 --region us-east-1
```

只在价格缓存超过 24 小时后更新；如果本地价格仍新鲜，会输出 `cached`：

```bash
python3 aws_price_tool.py update --service ec2 --region us-east-1
```

强制重新下载：

```bash
python3 aws_price_tool.py update --service ec2 --region us-east-1 --force
```

查看本地已缓存的价格表：

```bash
python3 aws_price_tool.py cached
```

分析本地资源：

```bash
python3 aws_price_tool.py analyze --resources examples/resources.sample.json
```

## 支持的输入格式

资源文件可以是 JSON 数组，也可以是包含 `resources`、`Resources`、`items`、`Items`、`instances` 或 `Instances` 的对象。

EC2 示例字段：

```json
[
  {
    "service": "ec2",
    "region": "us-east-1",
    "instanceType": "t3.micro",
    "operatingSystem": "Linux",
    "tenancy": "Shared",
    "quantity": 2,
    "hours": 730
  }
]
```

EBS 示例字段：

```json
[
  {
    "service": "ec2",
    "region": "us-east-1",
    "volumeType": "General Purpose",
    "sizeGb": 100
  }
]
```

RDS 示例字段：

```json
[
  {
    "service": "rds",
    "region": "us-east-1",
    "dbInstanceClass": "db.t3.micro",
    "databaseEngine": "MySQL",
    "deploymentOption": "Single-AZ",
    "quantity": 1
  }
]
```

## 说明

价格来源是 AWS Price List Bulk API 的公开端点：

`https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/`

后付费资源默认按 On-Demand 公开价格估算，不包含折扣、税费、免费额度、数据传输套餐或账号级优惠。
`run` 和新版 `analyze` 会单独扫描并摊销 Reserved Instances、Reserved DB Instances、Savings Plans 这类预付费承诺；但不会把它们抵扣到后付费资源上，因此结果用于本地估算和趋势判断，不等同于 AWS Cost Explorer 的最终账单。

当前扫描覆盖：

- EC2 实例：运行中实例按实际时间窗口估算；停止实例记录为 0。
- EBS 卷：按卷大小估算 GB-month。
- RDS 实例：可用实例按实际时间窗口估算。
- S3 桶：只记录桶清单；桶容量需要从 Inventory 或 CloudWatch 补充 `sizeGb`。
- Lambda 函数：只记录函数清单；费用需要请求次数和执行时长指标。
- 预付费承诺：EC2 Reserved Instances、RDS Reserved DB Instances、Savings Plans。

## 缓存策略

价格库策略：

- 本地价格文件保存在 `.aws-price-cache/<AWS服务>/<区域>.json`。
- 元数据保存在同目录的 `.meta.json`，记录更新时间和来源。
- `run`、`scan --update-prices` 和 `update` 默认跳过 24 小时内已经更新过的价格文件。
- `--price-cache-hours` 可调整缓存有效期；`--force` 或 `--force-price-refresh` 可强制更新。

资源缓存策略：

- 资源缓存保存在 `.aws-price-cache/resources/<服务>/<区域>.json`。
- 首次运行建议使用全量扫描；后续默认复用 6 小时内的资源缓存。
- `--resource-cache-hours` 可调整资源缓存有效期；`--full-refresh` 可强制全量重扫。
- 如果某个区域端点连接慢或 TLS 失败，可用 `--exclude-region` 暂时跳过。

后续建议实现的增量资源更新：

- 使用 CloudTrail `LookupEvents` 读取最近的管理事件，作为资源变更线索。
- 对创建、删除、启动、停止、修改类事件定位服务、区域和资源 ID。
- 对发生变更的服务/区域做小范围回填扫描，而不是直接信任事件内容更新费用字段。
- 保留周期性全量扫描作为校验，例如每天或每周一次，避免 CloudTrail 延迟、事件缺失或跨服务依赖导致资源库漂移。
