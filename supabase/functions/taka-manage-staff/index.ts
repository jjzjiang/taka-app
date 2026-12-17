import { createClient } from "npm:@supabase/supabase-js@2.120.0";

const project = Deno.env.get("SUPABASE_URL");
const serviceKey = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY");
if (!project || !serviceKey) throw new Error("Missing Supabase service configuration");

const auth = createClient(project, serviceKey, {
  auth: { persistSession: false, autoRefreshToken: false, detectSessionInUrl: false },
});
const scopeKeys = new Set(["titanium", "titanium_new", "silk", "ceramic"]);
const unavailable = () => Response.json({ code: "staff_account_unavailable" }, { status: 503 });

Deno.serve(async (req) => {
  if (req.method !== "POST") {
    return Response.json({ code: "method_not_allowed" }, { status: 405, headers: { Allow: "POST" } });
  }
  const denied = () => Response.json({ code: "TAKA_ADMIN_ACCESS_DENIED" }, { status: 403 });
  const authorization = req.headers.get("Authorization");
  const jwt = authorization?.match(/^Bearer (\S+)$/i)?.[1];
  if (!authorization || !jwt) return denied();

  try {
    const { data: identity, error: identityError } = await auth.auth.getUser(jwt);
    if (identityError || !identity.user) return denied();

    const isAdmin = await fetch(new URL("/rest/v1/rpc/taka_pos_admin_profile", project), {
      method: "POST",
      headers: { apikey: serviceKey, Authorization: authorization, "Content-Type": "application/json" },
      body: "{}",
    });
    if (isAdmin.status >= 500) return unavailable();
    if (!isAdmin.ok || (await isAdmin.json()) !== true) return denied();

    let input;
    try {
      input = await req.json();
    } catch {
      return Response.json({ code: "staff_account_invalid" }, { status: 400 });
    }
    if (!input || typeof input !== "object") {
      return Response.json({ code: "staff_account_invalid" }, { status: 400 });
    }
    const username = typeof input.username === "string" ? input.username.trim().toLowerCase() : "";
    const displayName = typeof input.display_name === "string" ? input.display_name.trim() : "";
    const password = typeof input.password === "string" ? input.password : "";
    const systems = input.systems;
    if (!/^[a-z0-9][a-z0-9_-]{1,31}$/.test(username) || !displayName || displayName.length > 100
      || password.length < 8 || new TextEncoder().encode(password).length > 72
      || !Array.isArray(systems) || systems.length < 1 || systems.length > 4
      || systems.some((scope) => !scopeKeys.has(scope))
      || new Set(systems).size !== systems.length) {
      return Response.json({ code: "staff_account_invalid" }, { status: 400 });
    }

    // The Auth insert trigger checks the creator's current category permissions
    // and writes the staff row and username in the same database transaction.
    const { data, error } = await auth.auth.admin.createUser({
      email: username + "@taka-retail-pos.streamlit.app",
      email_confirm: true,
      password,
      app_metadata: {
        taka_staff_create: { username, display_name: displayName, systems, created_by: identity.user.id },
      },
    });
    if (error) {
      if (error.code === "email_exists" || error.code === "user_already_exists") {
        return Response.json({ code: "staff_username_taken" }, { status: 409 });
      }
      if (error.code === "weak_password") {
        return Response.json({ code: "weak_password" }, { status: 400 });
      }
      return Response.json({ code: "staff_account_not_created" }, { status: 422 });
    }
    if (!data.user) return unavailable();
    return Response.json({ username }, { status: 201 });
  } catch {
    return unavailable();
  }
});
