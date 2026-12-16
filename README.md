# Taka 零售管理系统 · Streamlit 试用分支

这个分支使用 Supabase Retail Test，保留现有店员的收银、库存、个人流水和考勤。管理员与员工共用登录页，管理员另外可以进入管理后台。

## 更新已经部署的试用 App

1. 在 Supabase 的 Retail Test 项目打开 SQL Editor 并执行 `supabase/migrations/202612150002_taka_admin.sql`。脚本沿用现有商品、销售和考勤表。
2. 确认要使用的管理员账号已在 `taka_pos_staff` 里。项目所有者在 SQL Editor 按确认过的用户 UUID 将该账号的 `is_admin` 设为 `true`，品类范围沿用账号现有的 `systems`。
3. 把 `app.py`、`retail_api.py` 和 `admin_ui.py` 上传到 `streamlit-supabase-trial` 分支根目录并提交。该分支使用 `app.py` 作为 Streamlit 入口。现有 Streamlit Supabase 配置继续使用。
4. 等新的提交部署成功后重新登录，即可打开「管理后台」。旧版的 `main` 分支可以继续承担原有业务。

## 本次管理员页面

- 库存可查看各库位库存、增改商品、调整库存和在售状态。库存编辑有记录，提交时会检查这段期间是否已有销售或其他库存更新。
- 销售按品类和日期看员工流水、营业额和订单商品，也可导出当前页。
- 考勤按品类和日期看上下班时间与工时，可以勾选包含共用班次。
- 员工权限可以给已有并确认的 Supabase 登录账号分配品类，并修改员工账号状态。管理员的授予由项目所有者确认。

## 新数据与旧版功能

当前连接的是已有测试数据。正式商品和库存确认后再导入，历史流水按实际需求决定。旧版的批量入库、盘点底单、换货、毛利与净利润、经营收支、B2B、Lazada 和 BI 还需要按原口径接到 Supabase。
