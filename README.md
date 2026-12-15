# Taka 店员工作台 Streamlit 试用版

试用版接入已有 Supabase Retail Test 项目的店员权限、演示库存、销售流水和考勤。收银可搜索 SKU、修改数量和折扣、合并多个商品结账。桌面商品与购物车并排，窄屏使用 Streamlit 的自动换行布局。员工用现有 Supabase 账号登录。

## 部署

在 Streamlit Community Cloud 新建一项 App。仓库选 `jjzjiang/taka-app`，分支选 `streamlit-supabase-trial`，入口选 `streamlit_supabase_trial/app.py`。近入口的 `requirements.txt` 会提供依赖，Python 版本可用 3.12。

在试用 App 的 Advanced settings → Secrets 添加以下配置，把两个示例值换成 Retail Test 的项目地址和 Publishable key。

```toml
[supabase]
url = "https://你的项目ID.supabase.co"
publishable_key = "sb_publishable_..."
```

访问试用网址，登录并选一个品类。先用演示商品完成一笔订单，再打开库存和销售流水核对。试用版和之前的网页样板使用同一个 Supabase 测试数据集，在任一页结账都会扣减这个测试库的库存。

## 本地运行

在仓库根目录执行以下命令，并把同样的配置放到本地 `.streamlit/secrets.toml`，只供本地使用。

```sh
python -m pip install -r streamlit_supabase_trial/requirements.txt
python -m streamlit run streamlit_supabase_trial/app.py
```
