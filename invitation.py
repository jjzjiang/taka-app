import streamlit as st


_invitation_component = st.components.v2.component(
    "taka_invitation",
    html="""
    <form hidden>
      <h3>接受正式版邀请</h3>
      <label>新密码 <input name="password" type="password" autocomplete="new-password" required></label>
      <label>再次输入新密码 <input name="password_again" type="password" autocomplete="new-password" required></label>
      <button type="submit">保存新密码</button>
      <p role="status" aria-live="polite"></p>
    </form>
    """,
    css="""
    form { padding: 1rem; border: 1px solid var(--st-border-color, #c7c7c7); border-radius: .5rem; }
    form[hidden] { display: none; }
    label { display: block; margin: .6rem 0; }
    input { display: block; width: min(100%, 24rem); padding: .4rem; }
    button { margin-top: .4rem; padding: .4rem .8rem; }
    """,
    js="""
    export default function ({ data, parentElement, setTriggerValue }) {
      const fragment = new URLSearchParams(window.location.hash.slice(1));
      if (fragment.get("type") !== "invite" && fragment.get("error_code") !== "otp_expired") return;
      const accessToken = fragment.get("access_token");
      const hasError = fragment.has("error") || fragment.has("error_code");
      const clearLocation = (target) => {
        target.history.replaceState(target.history.state, "", target.location.pathname + target.location.search);
      };
      clearLocation(window);
      // Streamlit Community Cloud can mirror the invitation fragment in its same-origin outer frame.
      if (window.parent !== window) {
        try {
          if (window.parent.location.origin === window.location.origin) {
            const parentFragment = new URLSearchParams(window.parent.location.hash.slice(1));
            const matchingInvite = accessToken && parentFragment.get("access_token") === accessToken;
            const matchingExpiry = hasError && parentFragment.get("error_code") === "otp_expired";
            if (matchingInvite || matchingExpiry) clearLocation(window.parent);
          }
        } catch {
          // An external embedding page need not grant access to its address.
        }
      }

      const form = parentElement.querySelector("form");
      const status = form.querySelector("[role=status]");
      const password = form.elements.password;
      const confirmation = form.elements.password_again;
      const submit = form.querySelector("button");
      form.hidden = false;

      if (!accessToken || hasError) {
        submit.disabled = true;
        status.textContent = "邀请链接无效或已过期，请联系管理员。";
        return;
      }

      const headers = {
        apikey: data.publishable_key,
        Authorization: "Bearer " + accessToken,
        "Content-Type": "application/json",
      };
      form.onsubmit = async (event) => {
        event.preventDefault();
        if (!password.value || password.value !== confirmation.value) {
          status.textContent = "请填写两次相同的新密码。";
          return;
        }
        submit.disabled = true;
        status.textContent = "正在保存密码。";
        try {
          const response = await fetch(new URL("/auth/v1/user", data.url), {
            method: "PUT", headers, credentials: "omit", cache: "no-store",
            body: JSON.stringify({ password: password.value }),
          });
          if (!response.ok) {
            status.textContent = response.status === 401 || response.status === 403
              ? "邀请链接已失效，请联系管理员。"
              : "密码未保存，请换一个更长、更难猜的密码后再试。";
            return;
          }
          form.reset();
          form.hidden = true;
          headers.Authorization = "";
          setTriggerValue("completed", true);
        } catch {
          status.textContent = "连接中断，请检查网络后再试。";
        } finally {
          submit.disabled = false;
        }
      };
    }
    """,
)


def render_invitation(config):
    result = _invitation_component(
        data={"url": config.url, "publishable_key": config.publishable_key},
        key="taka_invitation", on_completed_change=lambda: None,
    )
    if result.completed:
        st.success("密码已保存。请用邮箱和新密码登录。")
