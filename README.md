# Taka 零售管理系统

正式版基于已经通过试用的 Streamlit + Supabase 工作台。原始 `app (2).py` 与仓库 `main` 的 `app.py` 内容一致。它是旧版业务流程和 Excel 列名的参考。生产分支的入口为 `app.py`。

## 正式环境

- 代码分支为 `streamlit-supabase-production`。原来的 Google Sheets 店面继续使用 `main`，演示站点继续使用 `streamlit-supabase-trial`。
- 使用独立的 Supabase 项目。按文件名顺序在该项目执行 `supabase/migrations/` 下的 SQL 文件。正式项目从空表起步，仓库没有演示种子、账号或凭据。
- 在 Supabase Authentication 自行关闭公开注册，并为第一位店长创建并确认账号。用 Authentication 里的 User UID 初始化店长。将下方的占位 UUID 换成这位店长的实际 UID，并按需调整品类。
- 在 Streamlit Community Cloud 建一个独立站点，选择仓库 `jjzjiang/taka-app`、分支 `streamlit-supabase-production`、入口 `app.py`。在站点私有 Secrets 中添加该正式项目的 `[supabase]`、`url` 和 `publishable_key`。普通用户使用 Supabase Auth，不需要 service role 密钥。

```sql
insert into public.taka_pos_staff (user_id, display_name, systems, is_admin)
select id, '店长', array['titanium_new','silk','titanium','ceramic'], true
from auth.users
where id = '替换为正式店长的 User UID'::uuid
  and email_confirmed_at is not null
returning display_name, systems, is_admin;
```

首个店长登录后，在「管理后台」的「员工权限」分配店员品类。店员的登录账号先在正式项目的 Supabase Authentication 建立并确认。

使用 Supabase 默认邀请邮件时，把 Auth 的 Site URL 设置成正式 Streamlit 网址。邀请链接跳转回正式站后，受邀用户可以自行设置密码。

## 导入与营业

- 「库存操作 → 批量建档」下载模板或上传兼容旧列名的 Excel/UTF-8 CSV。建档时必填商品名称和 SGD 售价。缺少 SKU 时会根据品类、名称和颜色生成 SKU。支持三个可售库位、坏货、应收数量及 SGD/CNY 进价。
- 「批量入库」按到货批次填写新增数量和批次编号。「批量盘点」输入盘点后的实际数量，空格保留现值，填零才会归零。旧表没有 SKU 时按品类内的商品名称加颜色匹配。一个文件最多 300 个 SKU，有不同业务日期时按日期拆开。
- 预览后才写入，整批一次提交。库存同时发生变化时需要重新预览。相同到货批次编号不会重复增加库存。单品也可直接编辑或在库位间调拨。
- 店员可收银、查库存、查本人销售流水并打卡。店长可查全员销售、考勤、商品毛利和出入库批次。缺少结账时 SGD 进价的订单会单独提示，商品毛利不含抽成或营运费用。
- 已迁移的旧表可在「管理后台 → 历史资料」搜索与导出。项目所有者需要在私有的 \`taka_migration.archive_readers\` 表授权指定店长。只有已启用且拥有四个品类权限的授权店长可以查阅。
- 新录销售和考勤使用正式版工作台。B2B、Lazada、经营净利润与提成、客户反馈、档期 BI、供应商与其他专项操作仍使用原系统，待迁移验收。

正式切换前，用一个管理员和一个店员在手机、电脑分别走通登录、库存上传、结账扣库、考勤和报表。验收后再发正式链接给员工。
