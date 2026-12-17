// Icons adapted from the existing Taka workbench's Lucide assets (ISC).
const icons = {
  search: '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.34-4.34"/>',
  plus: '<path d="M5 12h14M12 5v14"/>', minus: '<path d="M5 12h14"/>',
  close: '<path d="m18 6-12 12M6 6l12 12"/>',
  cart: '<path d="M16 10a4 4 0 0 1-8 0M3.1 6h17.8M3.4 5.5A2 2 0 0 0 3 6.7V20a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6.7a2 2 0 0 0-.4-1.2L18.6 2H5.4Z"/>',
  stock: '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
  orders: '<rect x="8" y="2" width="8" height="4" rx="1"/><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2m4 7h4m-4 5h4M8 11h.01M8 16h.01"/>',
  refresh: '<path d="M20 7a9 9 0 0 0-15-1L3 9m0-5v5h5m-4 8a9 9 0 0 0 15 1l2-3m0 5v-5h-5"/>',
};
const prices = new Intl.NumberFormat("en-SG", { style: "currency", currency: "SGD" });
const colors = { 黑: "#232b2a", 黑色: "#232b2a", 枫叶红: "#a04c37", 粉色: "#d28492", 银色: "#aab5b7", 金缮: "#a27a42", 金色: "#b29051", 蓝色: "#627d9b", 绿色: "#628a70", 白: "#eff0eb", 灰: "#8c9492" };

function node(tag, cls = "", value) {
  const element = document.createElement(tag);
  if (cls) element.className = cls;
  if (value !== undefined) element.textContent = value;
  return element;
}
function icon(name) {
  const holder = node("span");
  holder.innerHTML = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${icons[name]}</svg>`;
  return holder.firstElementChild;
}
function button(label, cls, action, glyph) {
  const element = node("button", cls);
  element.type = "button";
  if (glyph) element.append(icon(glyph));
  if (cls === "icon") {
    element.setAttribute("aria-label", label);
    element.title = label;
  } else element.append(document.createTextNode(label));
  element.addEventListener("click", action);
  return element;
}
const money = cents => prices.format(cents / 100);
const nonce = () => crypto.randomUUID().replaceAll("-", "");
const newOrderId = () => {
  const local = new Date(Date.now() + 8 * 60 * 60 * 1000).toISOString();
  return `ORD-${local.slice(0, 10).replaceAll("-", "")}-${local.slice(11, 19).replaceAll(":", "")}-${nonce()}`;
};

export default function ({ data, parentElement, setTriggerValue }) {
  const workspace = parentElement.querySelector(".till");
  if (!workspace) return;
  const tx = (cn, en) => data.lang === "en" ? en : cn;
  const cacheKey = `taka-till-v1-${data.bucket}`;
  let state = workspace.takaState;
  const recreate = !state || state.key !== cacheKey || state.lang !== data.lang;
  if (recreate) {
    let saved = {};
    try { saved = JSON.parse(sessionStorage.getItem(cacheKey) || "{}"); } catch { /* private mode */ }
    state = { key:cacheKey, lang:data.lang, cart:saved.cart || [], pending:saved.pending || null,
      view:saved.view || "pos", query:saved.query || "", cashier:saved.cashier || data.cashier,
      date:saved.date || data.date, pageSize:36, busy:false, selected:null, optionsOpen:false };
    workspace.takaState = state;
  }
  state.data = data;
  state.send = setTriggerValue;
  state.products = new Map(data.products.map(item => [item.id, item]));
  const remember = () => {
    const { cart, pending, query, view, cashier, date } = state;
    try { sessionStorage.setItem(cacheKey, JSON.stringify({ cart,pending,query,view,cashier,date })); } catch { /* private mode */ }
  };
  const event = (kind, order, target) => state.send("action", { kind, nonce:nonce(), scope:data.scope, order, target });
  if (data.reply && state.lastReply !== data.reply.nonce) {
    const reply = data.reply;
    state.lastReply = reply.nonce;
    state.busy = false;
    if (state.pending && reply.order_id === state.pending.id) {
      if (reply.level === "ok") { state.pending = null; state.cart = []; state.date = data.date; }
      else if (!reply.uncertain) state.pending = null;
      remember();
    }
    state.message = reply.message || "";
    state.level = reply.level || "ok";
  }

  if (recreate) {
    workspace.replaceChildren();
    const brand = node("div","brand");
    const labels = node("div");
    labels.append(node("h1","", tx("零售工作台","Retail workbench")), node("small","", "TAKA"));
    brand.append(node("span","mark","T"), labels);
    state.nav = node("nav","nav");
    state.nav.setAttribute("aria-label", tx("工作台页面","Workbench pages"));
    const tools = node("div","tools");
    tools.append(state.nav, button(tx("刷新库存和流水","Refresh inventory and sales"),"icon", () => event(state.view === "orders" ? "orders" : "refresh"),"refresh"));
    const head = node("div","head");
    const dept = node("select","system"); dept.setAttribute("aria-label",tx("当前品类","Department"));
    for (const group of data.systems) {
      const option = node("option","",group.label); option.value = group.id; dept.append(option);
    }
    dept.value = data.scope;
    dept.disabled = data.systems.length < 2 || !!state.pending;
    dept.addEventListener("change",() => { if (!state.pending) event("scope",undefined,dept.value); });
    const other = button(data.admin ? tx("管理后台","Admin") : tx("全部功能","Full workspace"),"quiet",() => event("full"),"orders");
    head.append(brand, dept, other, tools);
    state.department = dept;
    state.status = node("div","status");
    state.status.setAttribute("role","status");
    state.status.hidden = true;
    state.surface = node("div","surface");
    state.work = node("div","work");
    state.catalog = node("section","panel");
    state.cartPanel = node("section","panel cart-panel");
    state.desktopCart = node("div","desktop-cart");
    state.desktopCart.append(state.cartPanel);
    state.work.append(state.catalog,state.desktopCart);
    state.cartShortcut = button(tx("打开购物车","Open cart"),"primary mobile-cart", () => {
      state.cartDialogBody.append(state.cartPanel);
      state.cartSheet.showModal();
    },"cart");
    state.surface.append(state.work,state.cartShortcut);
    state.editor = node("dialog");
    state.editor.setAttribute("aria-label",tx("商品详情","Item details"));
    state.cartSheet = node("dialog","cart-sheet");
    state.cartSheet.setAttribute("aria-label",tx("购物车","Cart"));
    state.cartDialogBody = node("div");
    const cartHead = node("div","section-head");
    cartHead.append(node("h2","",tx("购物车","Cart")),button(tx("关闭购物车","Close cart"),"icon",() => state.cartSheet.close(),"close"));
    state.cartSheet.append(cartHead,state.cartDialogBody);
    state.cartSheet.addEventListener("close",() => state.desktopCart.append(state.cartPanel));
    workspace.append(head,state.status,state.surface,state.editor,state.cartSheet);
  }

  function status(message = state.message, level = state.level) {
    state.status.hidden = !message;
    state.status.textContent = message || "";
    state.status.dataset.level = level || "ok";
  }
  function mayAdd(item, qty, replaced = null) {
    const inCart = state.cart.filter(line => line.sku === item.id && line !== replaced).reduce((sum,line) => sum + line.qty,0);
    return !state.pending && !data.paused && !item.blocked && Number.isInteger(qty) && qty > 0 && inCart + qty <= item.available;
  }
  function add(item, qty, unit, line = null) {
    if (!mayAdd(item,qty,line)) {
      status(tx("超出可用库存，或订单正在核对。","Not enough stock, or an order is being checked."),"error");
      return false;
    }
    if (line) { line.qty = qty; line.unit = unit; }
    else {
      const matching = state.cart.find(row => row.sku === item.id && row.unit === unit);
      if (matching) matching.qty += qty;
      else state.cart.push({sku:item.id,qty,unit});
    }
    remember(); renderCart();
    return true;
  }
  function edit(item, line = null, inspect = false) {
    const head = node("div","section-head");
    head.append(node("h2","",[item.name,item.color].filter(Boolean).join(" · ")),button(tx("关闭","Close"),"icon",() => state.editor.close(),"close"));
    const body = node("div","dialog-body");
    if (inspect) {
      const where = tx(["货柜","展示","储物间"],["Cabinet","Display","Storage"]);
      item.locations.forEach((qty,index) => {
        const band = node("div","amount"); band.append(node("span","dim",where[index]),node("strong","number",qty)); body.append(band);
      });
      body.append(node("p","dim",`${tx("售价","Price")} ${money(item.unit)}`));
    } else {
      const fields = node("div","fields");
      const qty = node("input"); qty.type = "number"; qty.min = "1"; qty.step = "1"; qty.value = line?.qty || 1;
      const unit = node("input"); unit.type = "number"; unit.min = "0"; unit.step = "0.01"; unit.value = ((line?.unit ?? item.unit)/100).toFixed(2);
      const discount = node("select");
      [100,95,90,85,80,75,70,50].forEach(rate => {
        const option = node("option","",rate === 100 ? tx("原价","List price") : tx(`${rate / 10} 折`,`${100-rate}% off`));
        option.value = rate; discount.append(option);
      });
      discount.addEventListener("change",() => unit.value = (Math.round(item.unit*Number(discount.value)/100)/100).toFixed(2));
      const err = node("p","low"); err.setAttribute("role","status");
      for (const [label,input] of [[tx("数量","Quantity"),qty],[tx("折扣","Discount"),discount],[tx("成交单价 · SGD","Unit price · SGD"),unit]]) {
        const field = node("label","",label); field.append(input); fields.append(field);
      }
      body.append(fields,err,button(line ? tx("保存","Save") : tx("加入购物车","Add to cart"),"primary",() => {
        if (!/^\d+(\.\d{1,2})?$/.test(unit.value) || !Number.isSafeInteger(Math.round(Number(unit.value)*100))) {
          err.textContent = tx("请输入有效的价格，最多两位小数。","Enter a valid price with up to two decimals."); return;
        }
        if (add(item,Number(qty.value),Math.round(Number(unit.value)*100),line)) state.editor.close();
        else err.textContent = tx("数量超出可售库存。","Quantity exceeds available stock.");
      },line ? undefined : "plus"));
    }
    state.editor.replaceChildren(head,body);
    state.editor.showModal();
  }
  function catalogList() {
    const query = state.query.trim().toLocaleLowerCase();
    const found = data.products.filter(item => `${item.name} ${item.color} ${item.search || ""}`.toLocaleLowerCase().includes(query));
    state.catalogCount.textContent = found.length;
    state.catalogRows.replaceChildren();
    for (const item of found.slice(0,state.pageSize)) {
      const row = node("div","product");
      const name = node("button","item-name"); name.type = "button";
      const swatch = node("i","swatch"); swatch.style.backgroundColor = colors[item.rawColor || item.color] || "#829687";
      const details = node("span"); details.append(node("strong","",item.name),node("small","",item.color));
      name.append(swatch,details);
      name.addEventListener("click",() => edit(item,null,state.view === "stock" || data.paused || item.blocked || !!state.pending));
      const last = state.view === "stock" ? button(tx("查看库位","View stock locations"),"icon",() => edit(item,null,true),"stock") :
        button(`${tx("加入购物车","Add to cart")} · ${item.name} ${item.color}`,"icon",() => add(item,1,item.unit),"plus");
      if (state.view === "pos") last.disabled = !mayAdd(item,1);
      row.append(name,node("span",item.available < 3 ? "low number" : "number",item.available),node("span","number",money(item.unit)),last);
      state.catalogRows.append(row);
    }
    if (!found.length) state.catalogRows.append(node("p","empty",query ? tx("没有找到商品。","No matching items.") : tx("此品类暂无商品。","No items in this department.")));
    if (found.length > state.pageSize) state.catalogRows.append(button(tx("查看更多","Show more"),"quiet more",() => { state.pageSize += 36; catalogList(); }));
  }
  function renderCatalog() {
    state.catalog.replaceChildren();
    const head = node("div","section-head");
    head.append(node("h2","",state.view === "stock" ? tx("实时库存","Inventory") : tx("商品目录","Catalog")),state.catalogCount = node("span","pill"));
    const search = node("label","search"); search.append(icon("search"));
    const field = node("input"); field.type = "search"; field.value = state.query;
    field.placeholder = tx("搜索商品名称或颜色","Search product or colour"); field.setAttribute("aria-label",field.placeholder);
    field.addEventListener("input",() => {state.query = field.value; state.pageSize = 36; remember(); catalogList();}); search.append(field);
    const columns = node("div","catalog-head");
    for (const title of tx(["商品","可售","单价",""],["Product","Stock","Price",""])) columns.append(node("span","",title));
    state.catalogRows = node("div","catalog-body");
    state.catalog.append(head,search,columns,state.catalogRows); catalogList();
  }
  function renderOrders() {
    state.catalog.replaceChildren();
    const head = node("div","section-head"); head.append(node("h2","",tx("最近销售流水","Recent sales")));
    state.catalog.append(head);
    if (!data.orders?.length) {
      state.catalog.append(node("p","empty",data.orders ? tx("暂无销售流水。","No sales yet.") : tx("正在读取最近销售…","Loading recent sales…"))); return;
    }
    const columns = node("div","record dim");
    for (const title of tx(["日期 / 流水","商品","数量","金额"],["Date / order","Product","Qty","Amount"])) columns.append(node("span","",title));
    state.catalog.append(columns);
    for (const item of data.orders) {
      const row = node("div","record");
      const date = node("div","",item.date); date.append(node("small","",item.id));
      const product = node("div","",item.name); product.append(node("small","",item.color));
      row.append(date,product,node("span","number",item.qty),node("span","number",money(Math.round(Number(item.amount)*100))));
      state.catalog.append(row);
    }
  }
  function submit() {
    if (state.busy || data.paused) return;
    if (!state.pending) {
      if (!state.cart.length || !state.date || !state.cashier) return;
      state.pending = { id:newOrderId(), scope:data.scope, date:state.date, cashier:state.cashier,
        lines:state.cart.map(line => ({ ...line })) };
      remember();
    }
    state.busy = true; renderCart();
    if (state.cartSheet.open) state.cartSheet.close();
    status(tx("正在保存订单…","Saving the order…"));
    event("checkout",state.pending);
    const waiting = state.pending.id;
    setTimeout(() => {
      if (state.busy && state.pending?.id === waiting) {
        state.busy = false; renderCart();
        status(tx("未收到确认。可用同一编号核对或重试。","No confirmation. Check or retry using the same order ID."),"error");
      }
    },18000);
  }
  function renderCart() {
    const head = node("div","section-head");
    const qty = state.cart.reduce((sum,r) => sum+r.qty,0);
    const total = state.cart.reduce((sum,r) => sum+r.qty*r.unit,0);
    head.append(node("h2","",tx("当前购物车","Current cart")),node("span","pill",qty));
    state.cartPanel.replaceChildren(head);
    if (!state.cart.length) state.cartPanel.append(node("div","empty",tx("购物车为空。","Your cart is empty.")));
    for (const line of state.cart) {
      const item = state.products.get(line.sku);
      const row = node("div","cart-row");
      const name = button(item ? `${item.name} · ${item.color}` : tx("库存中找不到的商品","Item no longer in stock"),"item-name",() => edit(item,line));
      name.append(node("small","number",money(line.unit)));
      name.disabled = !!state.pending || !item;
      const stepper = node("div","stepper");
      const minus = button(tx("减少数量","Decrease quantity"),"icon",() => {
        if (--line.qty === 0) state.cart.splice(state.cart.indexOf(line),1);
        remember(); renderCart();
      },"minus");
      minus.disabled = !!state.pending;
      const plus = button(tx("增加数量","Increase quantity"),"icon",() => add(item,1,line.unit),"plus");
      plus.disabled = !item || !mayAdd(item,1);
      stepper.append(minus,node("span","number",line.qty),plus);
      row.append(name,stepper); state.cartPanel.append(row);
    }
    const footer = node("div","tender");
    if (state.cart.length) {
      const fields = data.admin ? node("details","fields") : node("div","fields");
      if (data.admin) {
        fields.open = state.optionsOpen;
        fields.append(node("summary","",tx("交易日期与销售员工","Sale date and cashier")));
        fields.addEventListener("toggle",() => { state.optionsOpen = fields.open; });
      }
      const day = node("label","",tx("交易日期","Sale date"));
      const input = node("input"); input.type = "date"; input.value = state.date; input.disabled = !!state.pending;
      input.addEventListener("change",() => { state.date = input.value; remember(); }); day.append(input); fields.append(day);
      if (data.admin) {
        const operator = node("label","",tx("实际销售员工","Cashier"));
        const selector = node("select"); selector.disabled = !!state.pending;
        for (const name of data.cashiers) { const option = node("option","",name); option.value = name; selector.append(option); }
        if (!data.cashiers.includes(state.cashier)) state.cashier = data.cashier;
        selector.value = state.cashier;
        selector.addEventListener("change",() => { state.cashier = selector.value; remember(); });
        operator.append(selector); fields.append(operator);
      }
      const clear = button(tx("清空购物车","Clear cart"),"quiet",() => {state.cart = []; remember(); renderCart();},"close");
      clear.disabled = !!state.pending;
      fields.append(clear); footer.append(fields);
    }
    const amount = node("div","amount"); amount.append(node("span","",tx("应收合计","Total")),node("strong","number",money(total)));
    const checkout = button(state.busy ? tx("正在提交…","Submitting…") : state.pending ? tx("核对或重试同一单","Check or retry this order") : tx("确认结账","Confirm sale"),"primary",submit,"cart");
    checkout.disabled = (!state.cart.length && !state.pending) || !!data.paused || state.busy;
    footer.append(amount,checkout); state.cartPanel.append(footer);
    state.cartShortcut.replaceChildren(icon("cart"),node("span","",`${tx("购物车","Cart")} · ${qty}`),node("span","number",money(total)));
    state.department.disabled = state.data.systems.length < 2 || !!state.pending;
    if (state.view === "pos" && state.catalogRows) catalogList();
  }
  function renderView() {
    const selling = state.view === "pos";
    state.work.classList.toggle("single",!selling);
    state.desktopCart.hidden = !selling;
    state.cartShortcut.hidden = !selling;
    state.nav.replaceChildren();
    for (const [key,label,glyph] of [["pos",tx("收银","Sell"),"cart"],["stock",tx("库存","Stock"),"stock"],["orders",tx("流水","Sales"),"orders"]]) {
      const action = button(label,"quiet",() => {
        state.view = key; remember(); renderView();
        if (key === "orders" && !state.data.orders) event("orders");
      },glyph);
      action.setAttribute("aria-pressed",String(state.view === key));
      state.nav.append(action);
    }
    if (state.view === "orders") renderOrders();
    else renderCatalog();
    if (selling) renderCart();
  }
  status(state.message || (data.paused ? tx("此品类只供查阅，暂不销售。","This department is read-only.") : ""));
  renderView();
  if (recreate && state.view === "orders" && !data.orders) event("orders");
}
