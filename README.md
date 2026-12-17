# Taka 零售管理系统

正式版基于已经通过试用的 Streamlit + Supabase 工作台。原始 `app (2).py` 与仓库 `main` 的 `app.py` 内容一致。它是旧版业务流程和 Excel 列名的参考。生产分支的入口为 `app.py`。

## 正式环境

- 代码分支为 `streamlit-supabase-production`。原来的 Google Sheets 店面继续使用 `main`，演示站点继续使用 `streamlit-supabase-trial`。
- 使用独立的 Supabase 项目。按文件名顺序在该项目执行 `supabase/migrations/` 下的 SQL 文件。正式项目从空表起步，仓库没有演示种子、账号或凭据。
- 将 `supabase/functions/taka-manage-staff/index.ts` 部署为同名 Supabase Edge Function，保留已登录用户的 JWT 验证。服务端管理密钥由 Supabase 提供。
- 在 Streamlit Community Cloud 选择仓库 `jjzjiang/taka-app`、正式分支 `streamlit-supabase-production`、入口 `app.py`。站点 Secrets 保留正式项目的 `[supabase]`、`url` 和 `publishable_key`。

### 首个店长

在 Supabase Authentication → Users → Create new user 创建内部账号 `taka-owner@taka-retail-pos.streamlit.app`，填写店长自行设置的密码，勾选 Auto Confirm User。接着在 SQL Editor 运行以下语句。

```sql
begin;

do $$
declare
  owner_id uuid;
  categories text[] := array['titanium_new','silk','titanium','ceramic'];
begin
  select id into strict owner_id
  from auth.users
  where email = 'taka-owner@taka-retail-pos.streamlit.app' and email_confirmed_at is not null;

  insert into public.taka_pos_staff (user_id, display_name, systems, enabled, is_admin)
  values (owner_id, '店长', categories, true, true)
  on conflict (user_id) do nothing;

  if not exists (
    select 1 from public.taka_pos_staff
    where user_id = owner_id and enabled and is_admin
      and systems <@ categories and categories <@ systems
  ) then
    raise exception 'TAKA_OWNER_ACCOUNT_CONFLICT';
  end if;

  insert into taka_accounts.logins (username, user_id)
  values ('taka-owner', owner_id)
  on conflict (username) do nothing;

  if not exists (select 1 from taka_accounts.logins where username = 'taka-owner' and user_id = owner_id) then
    raise exception 'TAKA_OWNER_LOGIN_CONFLICT';
  end if;

  insert into taka_migration.archive_readers(user_id) values (owner_id) on conflict do nothing;
end
$$;

commit;
```

店长在 App 登录页选择 `taka-owner`，输入自行设置的密码。在「管理后台 → 员工权限」可新增员工账号，设初始密码和品类。员工选账号、输密码即可。登录页只显示启用的登录账号。

## 导入与营业

- 「库存操作 → 批量建档」下载模板或上传兼容旧列名的 Excel/UTF-8 CSV。建档时必填商品名称和 SGD 售价。缺少 SKU 时会根据品类、名称和颜色生成 SKU。支持三个可售库位、坏货、应收数量及 SGD/CNY 进价。
- 「批量入库」按到货批次填写新增数量和批次编号。「批量盘点」输入盘点后的实际数量，空格保留现值，填零才会归零。旧表没有 SKU 时按品类内的商品名称加颜色匹配。一个文件最多 300 个 SKU，有不同业务日期时按日期拆开。
- 预览后才写入，整批一次提交。库存同时发生变化时需要重新预览。相同到货批次编号不会重复增加库存。单品也可直接编辑或在库位间调拨。
- 店员可收银、查库存、查本人销售流水并打卡。店长可查全员销售、考勤、商品毛利和出入库批次。缺少结账时 SGD 进价的订单会单独提示，商品毛利不含抽成或营运费用。
- 已迁移的旧表可在「管理后台 → 历史资料」搜索与导出。项目所有者需要在私有的 `taka_migration.archive_readers` 表授权指定店长。只有已启用且拥有四个品类权限的授权店长可以查阅。
- 新录销售和考勤使用正式版工作台。B2B、Lazada、经营净利润与提成、客户反馈、档期 BI、供应商与其他专项操作仍使用原系统，待迁移验收。

正式切换前，用一个管理员和一个店员在手机、电脑分别走通登录、库存上传、结账扣库、考勤和报表。验收后再发正式链接给员工。
