(() => {
  "use strict";

  const config = window.APP_CONFIG;
  const $ = (id) => document.getElementById(id);
  const elements = {
    login: $("login-button"),
    logout: $("logout-button"),
    signInCta: $("sign-in-cta"),
    sessionStatus: $("session-status"),
    appPanel: $("app-panel"),
    signedOutPanel: $("signed-out-panel"),
    form: $("item-form"),
    title: $("title"),
    description: $("description"),
    formMessage: $("form-message"),
    globalMessage: $("global-message"),
    list: $("items-list"),
    refresh: $("refresh-button"),
    loadMore: $("load-more-button"),
    save: $("save-button"),
    cancel: $("cancel-button"),
  };
  const accessTokenKey = "serverless-items.access-token";
  const verifierKey = "serverless-items.pkce-verifier";
  const stateKey = "serverless-items.oauth-state";
  let nextToken = null;
  let editingId = null;
  let latestLoad = 0;

  function randomValue(byteCount) {
    const bytes = new Uint8Array(byteCount);
    crypto.getRandomValues(bytes);
    return bytes;
  }

  function base64Url(bytes) {
    let binary = "";
    bytes.forEach((value) => { binary += String.fromCharCode(value); });
    return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/g, "");
  }

  async function signIn() {
    if (!config || !config.cognitoDomain || !config.clientId) {
      elements.globalMessage.textContent = "Frontend configuration is missing. Run the publish script after deployment.";
      return;
    }
    const verifier = base64Url(randomValue(48));
    const state = base64Url(randomValue(24));
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
    sessionStorage.setItem(verifierKey, verifier);
    sessionStorage.setItem(stateKey, state);
    const authorize = new URL("/oauth2/authorize", config.cognitoDomain);
    authorize.search = new URLSearchParams({
      client_id: config.clientId,
      response_type: "code",
      scope: "openid email profile",
      redirect_uri: window.location.origin + "/",
      state,
      code_challenge_method: "S256",
      code_challenge: base64Url(new Uint8Array(digest)),
    }).toString();
    window.location.assign(authorize.toString());
  }

  async function completeSignIn() {
    const url = new URL(window.location.href);
    if (url.searchParams.has("error")) {
      window.history.replaceState({}, document.title, window.location.pathname);
      elements.globalMessage.textContent = "Sign-in was not completed. Please try again.";
      return;
    }
    const code = url.searchParams.get("code");
    if (!code) return;
    const suppliedState = url.searchParams.get("state");
    const expectedState = sessionStorage.getItem(stateKey);
    const verifier = sessionStorage.getItem(verifierKey);
    sessionStorage.removeItem(stateKey);
    sessionStorage.removeItem(verifierKey);
    window.history.replaceState({}, document.title, window.location.pathname);
    if (!suppliedState || suppliedState !== expectedState || !verifier) {
      throw new Error("Sign-in could not be verified. Please try again.");
    }
    const response = await fetch(new URL("/oauth2/token", config.cognitoDomain), {
      method: "POST",
      headers: { "content-type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        grant_type: "authorization_code",
        client_id: config.clientId,
        code,
        redirect_uri: window.location.origin + "/",
        code_verifier: verifier,
      }),
    });
    const tokens = await response.json();
    if (!response.ok || !tokens.access_token) throw new Error("Sign-in failed. Please try again.");
    sessionStorage.setItem(accessTokenKey, tokens.access_token);
  }

  function token() {
    return sessionStorage.getItem(accessTokenKey);
  }

  function setSignedIn(signedIn) {
    elements.appPanel.hidden = !signedIn;
    elements.signedOutPanel.hidden = signedIn;
    elements.login.hidden = signedIn;
    elements.logout.hidden = !signedIn;
    elements.sessionStatus.textContent = signedIn ? "Signed in" : "Signed out";
  }

  async function api(path, options = {}) {
    const response = await fetch(config.apiBaseUrl + path, {
      ...options,
      headers: { Authorization: `Bearer ${token()}`, ...(options.body ? { "content-type": "application/json" } : {}), ...options.headers },
    });
    if (response.status === 401) {
      sessionStorage.removeItem(accessTokenKey);
      setSignedIn(false);
      throw new Error("Your sign-in expired. Sign in again to continue.");
    }
    if (response.status === 204) return null;
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.message || `Request failed (${response.status}).`);
    return payload;
  }

  // The form either adds a new item or edits the one named by editingId.
  function setEditing(item) {
    editingId = item ? item.id : null;
    elements.form.reset();
    elements.formMessage.textContent = "";
    if (item) {
      elements.title.value = item.title;
      elements.description.value = item.description;
    }
    elements.save.textContent = item ? "Save changes" : "Add item";
    elements.cancel.hidden = !item;
  }

  function makeItemCard(item) {
    const card = document.createElement("article");
    card.className = "item-card";
    const details = document.createElement("div");
    const title = document.createElement("h3");
    title.textContent = item.title;
    const description = document.createElement("p");
    description.textContent = item.description || "No description";
    const created = document.createElement("time");
    created.dateTime = item.createdAt;
    created.textContent = `Created ${new Date(item.createdAt).toLocaleString()}`;
    details.append(title, description, created);

    const controls = document.createElement("div");
    controls.className = "item-controls";
    const edit = document.createElement("button");
    edit.className = "small-button";
    edit.type = "button";
    edit.textContent = "Edit";
    edit.addEventListener("click", () => {
      setEditing(item);
      elements.title.focus();
      window.scrollTo({ top: 0, behavior: "smooth" });
    });
    const remove = document.createElement("button");
    remove.className = "small-button small-button-danger";
    remove.type = "button";
    remove.textContent = "Delete";
    remove.addEventListener("click", async () => {
      if (!window.confirm(`Delete "${item.title}"? This cannot be undone.`)) return;
      remove.disabled = true;
      try {
        await api(`/items/${encodeURIComponent(item.id)}`, { method: "DELETE" });
        if (editingId === item.id) setEditing(null);
        await loadItems();
      } catch (error) {
        elements.globalMessage.textContent = error.message;
        remove.disabled = false;
      }
    });
    controls.append(edit, remove);
    card.append(details, controls);
    return card;
  }

  async function loadItems(append = false) {
    // Only the newest request may draw, or quick clicks would list items twice.
    const thisLoad = ++latestLoad;
    elements.globalMessage.textContent = "";
    const suffix = append && nextToken ? `?nextToken=${encodeURIComponent(nextToken)}` : "";
    try {
      const payload = await api(`/items${suffix}`);
      if (thisLoad !== latestLoad) return;
      if (!append) elements.list.replaceChildren();
      if (!append && payload.items.length === 0) {
        const empty = document.createElement("p");
        empty.className = "empty-state";
        empty.textContent = "No items yet. Add your first one above.";
        elements.list.append(empty);
      } else {
        payload.items.forEach((item) => elements.list.append(makeItemCard(item)));
      }
      nextToken = payload.nextToken || null;
      elements.loadMore.hidden = !nextToken;
    } catch (error) {
      if (thisLoad === latestLoad) elements.globalMessage.textContent = error.message;
    }
  }

  async function saveItem(event) {
    event.preventDefault();
    elements.formMessage.textContent = "";
    elements.save.disabled = true;
    const body = JSON.stringify({ title: elements.title.value, description: elements.description.value });
    try {
      await api(editingId ? `/items/${encodeURIComponent(editingId)}` : "/items", {
        method: editingId ? "PUT" : "POST",
        body,
      });
      setEditing(null);
      await loadItems();
    } catch (error) {
      elements.formMessage.textContent = error.message;
    } finally {
      elements.save.disabled = false;
    }
  }

  async function signOut() {
    sessionStorage.removeItem(accessTokenKey);
    setSignedIn(false);
    const logout = new URL("/logout", config.cognitoDomain);
    logout.search = new URLSearchParams({
      client_id: config.clientId,
      logout_uri: window.location.origin + "/",
    }).toString();
    window.location.assign(logout.toString());
  }

  async function initialize() {
    if (!config || !config.apiBaseUrl || !config.cognitoDomain || !config.clientId) {
      elements.globalMessage.textContent = "Frontend configuration is missing. Run the publish script after deployment.";
      return;
    }
    try {
      await completeSignIn();
      const signedIn = Boolean(token());
      setSignedIn(signedIn);
      if (signedIn) await loadItems();
    } catch (error) {
      sessionStorage.removeItem(accessTokenKey);
      setSignedIn(false);
      elements.globalMessage.textContent = error.message;
    }
  }

  elements.login.addEventListener("click", signIn);
  elements.signInCta.addEventListener("click", signIn);
  elements.logout.addEventListener("click", signOut);
  elements.form.addEventListener("submit", saveItem);
  elements.cancel.addEventListener("click", () => setEditing(null));
  elements.refresh.addEventListener("click", () => loadItems());
  elements.loadMore.addEventListener("click", () => loadItems(true));
  initialize();
})();
