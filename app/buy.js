// The buyer's page (app/buy.py): pay for a report from a browser wallet, the way an agent pays (SPEC §3).
//
// 1. Send the request without payment. The API answers 402 with PAYMENT-REQUIRED (base64 JSON).
// 2. Check the offer as the agent client does (SPEC §7), then have the wallet sign the EIP-3009
//    TransferWithAuthorization for it (eth_signTypedData_v4). Signing moves nothing.
// 3. Send the request again with PAYMENT-SIGNATURE. The API verifies, serves the report and only
//    then settles; PAYMENT-RESPONSE carries the transaction hash.
"use strict";

(() => {
  const CHAIN = {
    id: 84532,
    hex: "0x14a34",
    caip: "eip155:84532",
    name: "Base Sepolia",
    rpc: "https://sepolia.base.org",
    explorer: "https://sepolia.basescan.org",
  };
  const MAX_ATOMIC = 1000000n; // $1 per payment, the agent client's cap (SPEC §7)
  const MAX_SIGNING_WINDOW = 600; // seconds a signed payment may stay valid, the agent client's limit (SPEC §7, review F6)
  const TOKEN_PRICES = "GET /v1/token-prices";
  const ESTIMATE = "POST /v1/estimate";
  const HINTS = "/buy/models.json"; // vendor names and model ids for the price form, never prices
  const VENDOR_PATTERN = /^[A-Za-z0-9_.-]+(,[A-Za-z0-9_.-]+)*$/;
  const BILLING_MODELS = { api: "API, pay as you go", team: "Team plan", enterprise: "Enterprise plan" };
  const TOKEN_CLASSES = {
    input: "Input",
    output: "Output",
    cache_write_5m: "Cache write, 5 min",
    cache_write_1h: "Cache write, 1 hour",
    cache_read: "Cache read",
    web: "Web search",
  };
  // The facilitator's refusal codes (x402 SDK), in words. Any other code is shown as it is.
  const NO_FUNDS = "Your wallet doesn't hold enough test USDC on Base Sepolia. Get some free at faucet.circle.com, then try again. Nothing was charged.";
  const BAD_SIGNATURE = "The API couldn't verify your wallet's signature. Nothing was charged.";
  const REASONS = {
    insufficient_funds: NO_FUNDS,
    invalid_exact_evm_insufficient_balance: NO_FUNDS,
    invalid_exact_evm_payload_signature: BAD_SIGNATURE,
    invalid_exact_evm_failed_to_verify_signature: BAD_SIGNATURE,
    invalid_exact_evm_payload_undeployed_smart_wallet:
      "This is a smart wallet that isn't deployed on Base Sepolia yet, so its signature can't be checked. Use a regular wallet account. Nothing was charged.",
    invalid_exact_evm_payload_authorization_valid_before: "The signed payment expired before it reached the API. Try again. Nothing was charged.",
  };

  const $ = (id) => document.getElementById(id);
  const wallets = new Map(); // EIP-6963 announcements, by uuid
  let meta = null; // GET /v1/meta
  let provider = null;
  let account = null;
  let balance = null; // atomic test USDC, a BigInt
  let busy = false;
  let lastReport = null; // { filename, data }
  let vendorList = []; // the vendors /buy/models.json last named
  let hintsAsked = 0; // so a slow answer never overwrites a newer one
  let hintsTimer = null;

  // ---------- small helpers ----------

  const el = (tag, attrs = {}, ...children) => {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (key === "class") node.className = value;
      else node.setAttribute(key, value);
    }
    for (const child of children.flat()) {
      if (child != null) node.append(child instanceof Node ? child : String(child));
    }
    return node;
  };
  const link = (href, text) => el("a", { href, target: "_blank", rel: "noopener" }, text);
  const short = (address) => `${address.slice(0, 6)}…${address.slice(-4)}`;
  const same = (a, b) => typeof a === "string" && typeof b === "string" && a.toLowerCase() === b.toLowerCase();
  const usdcText = (atomic) => {
    const value = BigInt(atomic);
    const whole = value / 1000000n;
    const cents = (value % 1000000n).toString().padStart(6, "0").replace(/0+$/, "").padEnd(2, "0");
    return `$${whole}.${cents}`;
  };
  const money = (value, digits = 2) =>
    value == null
      ? "—"
      : `$${Number(value).toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: Math.max(digits, 4) })}`;
  const count = (value) => (value == null ? "—" : Number(value).toLocaleString("en-US"));
  const percent = (value) => `${Math.round(Number(value) * 1000) / 10}%`;

  const toBase64 = (object) => {
    const bytes = new TextEncoder().encode(JSON.stringify(object));
    let binary = "";
    for (const byte of bytes) binary += String.fromCharCode(byte);
    return btoa(binary);
  };
  const fromBase64 = (text) => JSON.parse(new TextDecoder().decode(Uint8Array.from(atob(text), (c) => c.charCodeAt(0))));
  const randomNonce = () => {
    const bytes = crypto.getRandomValues(new Uint8Array(32));
    return `0x${Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("")}`;
  };

  const setStatus = (node, text, kind = "") => {
    node.className = `status ${kind}`.trim();
    node.replaceChildren(...(Array.isArray(text) ? text : [text]));
  };
  const walletStatus = (text, kind) => setStatus($("wallet-status"), text, kind);
  const status = (text, kind) => setStatus($("status"), text, kind);

  const walletError = (error) => {
    if (error && error.code === 4001) return "You declined in your wallet. Nothing was charged.";
    if (error && error.code === -32002) return "Your wallet already has a request open: finish it in the wallet first.";
    return (error && error.message) || String(error);
  };

  // Whether a failed wallet_switchEthereumChain means the wallet doesn't know the chain yet (4902), so the
  // page should offer to add it. Rabby wraps that error: its own code is -32603, and the 4902 is in
  // data.originalError.code (review F5). A decline (4001) or any other error is not this.
  const unknownChain = (error) => error?.code === 4902 || error?.data?.originalError?.code === 4902;

  // ---------- wallets (EIP-6963, with window.ethereum as the fallback) ----------

  window.addEventListener("eip6963:announceProvider", (event) => {
    const { info, provider: announced } = event.detail || {};
    if (info && info.uuid && announced && typeof announced.request === "function") {
      wallets.set(info.uuid, { name: info.name || "Wallet", provider: announced });
      renderWalletChoice();
    }
  });

  const renderWalletChoice = () => {
    const choice = $("wallet-choice");
    const previous = choice.value;
    choice.replaceChildren(...Array.from(wallets, ([uuid, wallet]) => el("option", { value: uuid }, wallet.name)));
    if (wallets.has(previous)) choice.value = previous;
    choice.hidden = wallets.size < 2 || account != null;
    if (!account) {
      $("connect").textContent = wallets.size === 1 ? `Connect ${wallets.values().next().value.name}` : "Connect wallet";
    }
  };

  const pickProvider = () => {
    if (wallets.size) return (wallets.get($("wallet-choice").value) || wallets.values().next().value).provider;
    if (window.ethereum && typeof window.ethereum.request === "function") return window.ethereum;
    return null;
  };

  const noWallet = () =>
    walletStatus(
      [
        "No browser wallet found. Install ",
        link("https://metamask.io/download/", "MetaMask"),
        " or ",
        link("https://www.coinbase.com/wallet/downloads", "Coinbase Wallet"),
        ", then reload this page.",
      ],
      "bad",
    );

  const connect = async () => {
    const chosen = pickProvider();
    if (!chosen) {
      noWallet();
      return false;
    }
    walletStatus("Approve the connection in your wallet…");
    const accounts = await chosen.request({ method: "eth_requestAccounts" });
    if (!accounts || !accounts.length) throw new Error("The wallet shared no account.");
    if (provider !== chosen && typeof chosen.on === "function") {
      chosen.on("accountsChanged", (next) => {
        account = (next && next[0]) || null;
        refreshWallet().catch((error) => walletStatus(walletError(error), "bad"));
      });
      chosen.on("chainChanged", () => refreshWallet().catch((error) => walletStatus(walletError(error), "bad")));
    }
    provider = chosen;
    account = accounts[0];
    await ensureChain();
    await refreshWallet();
    return true;
  };

  const ensureChain = async () => {
    const current = await provider.request({ method: "eth_chainId" });
    if (Number.parseInt(current, 16) === CHAIN.id) return;
    walletStatus(`Approve the switch to ${CHAIN.name} in your wallet…`);
    try {
      await provider.request({ method: "wallet_switchEthereumChain", params: [{ chainId: CHAIN.hex }] });
    } catch (error) {
      if (!unknownChain(error)) throw error;
      await provider.request({
        method: "wallet_addEthereumChain",
        params: [
          {
            chainId: CHAIN.hex,
            chainName: CHAIN.name,
            nativeCurrency: { name: "Sepolia Ether", symbol: "ETH", decimals: 18 },
            rpcUrls: [CHAIN.rpc],
            blockExplorerUrls: [CHAIN.explorer],
          },
        ],
      });
    }
    const after = await provider.request({ method: "eth_chainId" });
    if (Number.parseInt(after, 16) !== CHAIN.id) throw new Error(`Switch your wallet to ${CHAIN.name}, then try again.`);
  };

  const readBalance = async () => {
    // USDC balanceOf(account), read through the wallet's own node.
    const data = `0x70a08231${account.slice(2).toLowerCase().padStart(64, "0")}`;
    const result = await provider.request({ method: "eth_call", params: [{ to: meta.asset, data }, "latest"] });
    return BigInt(result && result !== "0x" ? result : 0);
  };

  const refreshWallet = async () => {
    $("connect").hidden = account != null;
    $("wallet-choice").hidden = account != null || wallets.size < 2;
    $("wallet-facts").hidden = account == null;
    if (!account) {
      walletStatus("Your wallet disconnected. Connect it again to buy.");
      return;
    }
    $("wallet-address").textContent = account;
    const chain = Number.parseInt(await provider.request({ method: "eth_chainId" }), 16);
    $("wallet-network").textContent = chain === CHAIN.id ? CHAIN.name : `Chain ${chain}: switch to ${CHAIN.name}`;
    balance = null;
    $("wallet-balance").textContent = "…";
    if (chain === CHAIN.id && meta) {
      try {
        balance = await readBalance();
        $("wallet-balance").textContent = usdcText(balance);
      } catch {
        $("wallet-balance").textContent = "couldn't read it";
      }
    } else {
      $("wallet-balance").textContent = "—";
    }
    const cheapest = meta ? meta.routes.reduce((low, route) => (BigInt(route.amount) < low ? BigInt(route.amount) : low), MAX_ATOMIC) : 0n;
    if (balance != null && balance < cheapest) {
      walletStatus(
        ["This wallet has too little test USDC. Get some free at ", link("https://faucet.circle.com/", "faucet.circle.com"), " (Base Sepolia)."],
        "bad",
      );
    } else {
      walletStatus("Connected. Choose a report below.", "ok");
    }
  };

  // ---------- paying ----------

  const route = (key) => meta && meta.routes.find((r) => `${r.method} ${r.path}` === key);

  // A signed payment is like cash to the receiver until it expires, so the wallet never signs a long window.
  // Null when `maxTimeoutSeconds` is a whole number of seconds from 1 to 600, else why the page refuses.
  const signingWindowProblem = (offer) => {
    const seconds = offer.maxTimeoutSeconds;
    if (Number.isSafeInteger(seconds) && seconds > 0 && seconds <= MAX_SIGNING_WINDOW) return null;
    const asked = Number.isSafeInteger(seconds) && seconds > 0 ? `${seconds} seconds` : "no valid time limit";
    return `The API asked for a payment that stays valid for ${asked}. This page signs only for ${MAX_SIGNING_WINDOW} seconds or less, because a signed payment is like cash until it expires. Nothing was charged.`;
  };

  // What the agent client refuses before it signs (SPEC §7), plus: exactly the price the page shows.
  const checkOffer = (required, key) => {
    if (!required || required.x402Version !== 2 || !Array.isArray(required.accepts)) {
      throw new Error("The API's payment request isn't x402 v2.");
    }
    const offer = required.accepts.find((o) => o.scheme === "exact" && o.network === CHAIN.caip);
    if (!offer) throw new Error(`The API asked for a payment that isn't on ${CHAIN.name}. Nothing was signed.`);
    if (!same(offer.asset, meta.asset)) throw new Error("The API asked for a token other than USDC. Nothing was signed.");
    if (!same(offer.payTo, meta.pay_to)) throw new Error("The API asked to pay an unexpected address. Nothing was signed.");
    const amount = BigInt(offer.amount);
    if (amount <= 0n || amount > MAX_ATOMIC) throw new Error("The price is above the $1 cap per payment. Nothing was signed.");
    if (amount !== BigInt(route(key).amount)) throw new Error("The price asked differs from the listed price. Nothing was signed.");
    const tooLong = signingWindowProblem(offer);
    if (tooLong) throw new Error(tooLong);
    if (!offer.extra || !offer.extra.name || !offer.extra.version) throw new Error("The API's payment request lacks the token's signing domain.");
    return offer;
  };

  const sign = async (offer) => {
    const now = Math.floor(Date.now() / 1000);
    const authorization = {
      from: account,
      to: offer.payTo,
      value: String(offer.amount),
      validAfter: "0",
      validBefore: String(now + offer.maxTimeoutSeconds),
      nonce: randomNonce(),
    };
    const typedData = {
      types: {
        EIP712Domain: [
          { name: "name", type: "string" },
          { name: "version", type: "string" },
          { name: "chainId", type: "uint256" },
          { name: "verifyingContract", type: "address" },
        ],
        TransferWithAuthorization: [
          { name: "from", type: "address" },
          { name: "to", type: "address" },
          { name: "value", type: "uint256" },
          { name: "validAfter", type: "uint256" },
          { name: "validBefore", type: "uint256" },
          { name: "nonce", type: "bytes32" },
        ],
      },
      primaryType: "TransferWithAuthorization",
      domain: { name: offer.extra.name, version: offer.extra.version, chainId: CHAIN.id, verifyingContract: offer.asset },
      message: authorization,
    };
    const signature = await provider.request({ method: "eth_signTypedData_v4", params: [account, JSON.stringify(typedData)] });
    return { authorization, signature };
  };

  const readJson = async (response) => {
    try {
      return await response.json();
    } catch {
      return null;
    }
  };

  // When the signed payment expires, in the buyer's own time: after it, an unsettled payment never settles.
  const expiry = (validBefore) =>
    new Date(Number(validBefore) * 1000).toLocaleString("en-US", {
      month: "short",
      day: "numeric",
      hour: "numeric",
      minute: "2-digit",
      timeZoneName: "short",
    });

  // After the API tried to settle a signed payment without confirming it, it may have gone through.
  // `sent` is the authorization the wallet signed: the buyer's address, the amount and when it expires.
  const mayBeCharged = (sent, why) => [
    `You got no report, but the payment may have gone through: ${why}. `,
    "Before you try again, check your address's USDC transfers on Basescan: ",
    link(`${CHAIN.explorer}/address/${sent.from}#tokentxns`, short(sent.from)),
    `. Look for ${usdcText(sent.value)} sent to ${short(sent.to)}. The signed payment can still go through until ${expiry(sent.validBefore)}. `,
    "If nothing shows by then, nothing was charged.",
  ];

  // What a failed request means for the buyer. "Nothing was charged" only where it's certain: nothing was
  // signed yet (`sent` is null), or the API refused the payment or the request before trying to settle.
  // `required` is the decoded PAYMENT-REQUIRED, `settlement` the decoded PAYMENT-RESPONSE, `body` the JSON.
  const failureMessage = ({ status, statusText, settlement, required, body, sent }) => {
    if (sent && status === 402 && settlement) {
      if (settlement.transaction) {
        return [
          "The payment didn't settle on chain",
          settlement.errorReason ? ` (${settlement.errorReason})` : "",
          ". Check the transaction: ",
          link(`${CHAIN.explorer}/tx/${settlement.transaction}`, short(settlement.transaction)),
          ". You got no report.",
        ];
      }
      const reason = settlement.errorReason || "settlement failed";
      return mayBeCharged(sent, reason === "settlement_unconfirmed" ? "the API couldn't confirm it settled" : `the settlement failed (${reason})`);
    }
    if (status === 402) {
      const reason = (required && required.error) || "payment refused";
      // A used nonce means this very signed payment has already been settled once: that's a charge.
      if (sent && reason === "invalid_exact_evm_nonce_already_used") return mayBeCharged(sent, "the API says this signed payment was already used");
      return REASONS[reason] || `The API refused the payment (${reason}). Nothing was charged.`;
    }
    if (status === 422) {
      const problems = Array.isArray(body && body.detail) ? body.detail.map((p) => `${(p.loc || []).slice(1).join(".")}: ${p.msg}`) : [];
      return `The API rejected the request, so nothing was charged. ${problems.join("; ")}`.trim();
    }
    const message = (body && body.error) || statusText || "error";
    // A server error after the payment was sent can hide a settlement: the tunnel's timeout (524), say.
    if (sent && status >= 500) return mayBeCharged(sent, `the API answered ${status}: ${message}`);
    return `The API answered ${status}: ${message}. Nothing was charged.`;
  };

  const failure = async (response, settlement = null, sent = null) => {
    const header = response.headers.get("PAYMENT-REQUIRED");
    let required = null;
    try {
      required = header ? fromBase64(header) : null;
    } catch {
      required = null;
    }
    const body = response.status === 402 ? null : await readJson(response);
    return failureMessage({ status: response.status, statusText: response.statusText, settlement, required, body, sent });
  };

  const buy = async (key, url, init, render, filename) => {
    if (busy) return;
    busy = true;
    lockForms(true);
    $("result").hidden = false;
    $("receipt").hidden = true;
    $("report-actions").hidden = true;
    $("report").replaceChildren();
    lastReport = null;
    // Show the status now, not only at the end. If the wallet's window doesn't come to the front, the buyer
    // would otherwise be left looking at a form where nothing seems to happen.
    // Instant, not smooth: a smooth scroll can stall (in a background tab, say) and leave the status out of view.
    const showStatus = () => $("result").scrollIntoView({ block: "start" });
    status("Checking your wallet…");
    showStatus();
    try {
      if (!account && !(await connect())) {
        status("Connect a wallet first.", "bad");
        return;
      }
      await ensureChain();
      status("Asking the API for the price…");
      const offered = await fetch(url, init({}));
      if (offered.status !== 402) {
        status(await failure(offered), "bad");
        return;
      }
      const required = fromBase64(offered.headers.get("PAYMENT-REQUIRED") || "");
      const offer = checkOffer(required, key);
      if (balance != null && balance < BigInt(offer.amount)) {
        status(["Your wallet holds too little test USDC for this. Get some free at ", link("https://faucet.circle.com/", "faucet.circle.com"), "."], "bad");
        return;
      }
      status(
        `Approve the payment of ${usdcText(offer.amount)} test USDC in your wallet… If no wallet window opened, click your wallet's icon in the browser's toolbar.`,
      );
      showStatus(); // again: connecting may have grown the wallet card above and moved this section down
      const payload = await sign(offer);
      const paymentPayload = { x402Version: 2, payload, accepted: offer, resource: required.resource };
      if (required.extensions) paymentPayload.extensions = required.extensions;
      status("Paying and fetching your report…");
      let paid;
      try {
        paid = await fetch(url, init({ "PAYMENT-SIGNATURE": toBase64(paymentPayload) }));
      } catch {
        // Sent, then no answer: the API may have settled it.
        status(mayBeCharged(payload.authorization, "the API didn't answer"), "bad");
        return;
      }
      const header = paid.headers.get("PAYMENT-RESPONSE");
      const settlement = header ? fromBase64(header) : null;
      if (!paid.ok) {
        status(await failure(paid, settlement, payload.authorization), "bad");
        return;
      }
      const data = await paid.json();
      status("Paid. Here is your report.", "ok");
      $("receipt-amount").textContent = `${usdcText(offer.amount)} test USDC, from ${short(account)}`;
      const tx = settlement && settlement.transaction;
      $("receipt-tx").replaceChildren(tx ? link(`${CHAIN.explorer}/tx/${tx}`, tx) : "—");
      $("receipt").hidden = false;
      $("report").replaceChildren(...render(data));
      lastReport = { filename: filename(data), data };
      $("report-actions").hidden = false;
      refreshWallet().catch(() => {});
    } catch (error) {
      status(walletError(error), "bad");
    } finally {
      busy = false;
      lockForms(false);
      $("result").scrollIntoView({ behavior: "smooth", block: "start" });
    }
  };

  // Unlocked, a form's button works only while its route is on sale (listed in /v1/meta).
  const lockForms = (locked) => {
    for (const form of document.querySelectorAll("form.product")) {
      const listed = route(form.querySelector("[data-route]").dataset.route);
      form.querySelector("button[type=submit]").disabled = locked || !listed;
    }
  };

  // ---------- rendering the reports ----------

  const table = (headers, rows, numeric = []) =>
    el(
      "div",
      { class: "table-wrap" },
      el(
        "table",
        {},
        el("thead", {}, el("tr", {}, headers.map((h, i) => el("th", numeric.includes(i) ? { class: "num" } : {}, h)))),
        el(
          "tbody",
          {},
          rows.map((row) =>
            el(
              "tr",
              row.picked ? { class: "picked" } : {},
              row.cells.map((cell, i) => el("td", numeric.includes(i) ? { class: "num" } : {}, cell)),
            ),
          ),
        ),
      ),
    );

  // A tiered row's prompt-length tier in words: "prompt over 100k tokens" (SPEC §4.2).
  const contextTier = (item) => {
    if (!item.context_tier || item.context_tier === "default") return null;
    const limit = item.context_threshold_tokens == null ? "the threshold" : `${count(item.context_threshold_tokens / 1000)}k tokens`;
    if (item.context_tier === "gt_threshold") return `prompt over ${limit}`;
    if (item.context_tier === "le_threshold") return `prompt up to ${limit}`;
    return item.context_tier;
  };

  const renderTokenPrices = (report) => {
    const items = report.items || [];
    const parts = [
      el(
        "p",
        {},
        `Snapshot of ${report.snapshot_date}, ${report.unit || "USD per 1M tokens"}. `,
        `${items.length} ${items.length === 1 ? "price" : "prices"}.`,
      ),
    ];
    if (!items.length) {
      parts.push(el("p", { class: "muted" }, "No model matched your filters."));
      return parts;
    }
    parts.push(
      table(
        ["Model", "Vendor", "Input", "Output", "Cache read", "Cache write 5 min", "Cache write 1 h"],
        items.map((item) => {
          const p = item.usd_per_1m || {};
          const name = [item.model_id];
          const tier = contextTier(item);
          if (tier) name.push(el("span", { class: "tag" }, tier));
          if (item.is_stale) name.push(el("span", { class: "tag" }, "stale"));
          return {
            cells: [name, item.vendor, money(p.input), money(p.output), money(p.cache_read), money(p.cache_write_5m), money(p.cache_write_1h)],
          };
        }),
        [2, 3, 4, 5, 6],
      ),
    );
    const sources = (report.sources || []).map((s) => s.id).join(", ");
    if (sources) parts.push(el("p", { class: "muted" }, `Sources: ${sources}. Derived data, not vendor-confirmed live pricing.`));
    return parts;
  };

  const renderEstimate = (estimate) => {
    const inputs = estimate.inputs || {};
    const headline = estimate.headline || {};
    const byBilling = estimate.cost_by_billing_model || {};
    const parts = [
      el(
        "p",
        { class: "muted" },
        `${BILLING_MODELS[headline.billing_model] || headline.billing_model}, ${inputs.team_size} developers for ${inputs.duration_weeks} weeks${inputs.usage_profile === "vendor_figure" ? ", on generally accepted usage (a vendor figure, not measured)" : ""}`,
      ),
      el("p", { class: "headline" }, money(headline.total_usd)),
      el("h3", {}, "Cost under each billing model"),
      table(
        ["Billing model", "Total", "How it's counted"],
        Object.entries(byBilling).map(([model, cost]) => ({
          picked: model === headline.billing_model,
          cells: [BILLING_MODELS[model] || model, money(cost.total_usd), cost.basis || ""],
        })),
        [1],
      ),
    ];
    if (estimate.leverage_ratio != null) {
      parts.push(
        el("p", {}, `API list price of the same usage: ${money(estimate.list_cost_usd)}. One dollar of Team plan buys ${estimate.leverage_ratio}× its worth at API prices.`),
      );
    }
    if (Array.isArray(estimate.by_model) && estimate.by_model.length) {
      parts.push(
        el("h3", {}, "List cost by model"),
        table(
          ["Model", "Share of tokens", "List cost"],
          estimate.by_model.map((m) => ({ cells: [m.model_id, percent(m.share), money(m.list_cost_usd)] })),
          [1, 2],
        ),
      );
    }
    const tokens = estimate.tokens_by_class || {};
    const listCost = estimate.list_cost_by_class || {};
    const classes = Object.keys(TOKEN_CLASSES).filter((c) => c in tokens || c in listCost);
    if (classes.length) {
      parts.push(
        el("h3", {}, "Tokens and list cost by class"),
        table(
          ["Class", "Tokens", "List cost"],
          classes.map((c) => ({ cells: [TOKEN_CLASSES[c], c in tokens ? count(tokens[c]) : "—", money(listCost[c])] })),
          [1, 2],
        ),
      );
    }
    const assumptions = estimate.assumptions || {};
    const profile = assumptions.usage_profile || {};
    const notes = [profile.label, ...(assumptions.notes || [])].filter(Boolean);
    if (notes.length) parts.push(el("h3", {}, "Assumptions"), el("ul", {}, notes.map((n) => el("li", {}, n))));
    const { source, conversion } = profile;
    if (source && conversion) {
      // Generally accepted usage: a published cost turned into tokens. Show where it comes from and every step.
      const page = /^https:\/\//.test(source.url || "") ? link(source.url, source.title || source.url) : source.title;
      parts.push(
        el("h3", {}, "How the usage was derived"),
        el(
          "p",
          {},
          `${source.publisher}, `,
          page,
          `: "${source.quote}". ${source.page_date ? `The page is dated ${source.page_date}` : "The page has no date"}; retrieved ${source.retrieved_on}. ${source.basis || ""}`,
        ),
        el("ol", {}, (conversion.method || []).map((step) => el("li", {}, step))),
        el("p", {}, "It assumes:"),
        el("ul", {}, (conversion.assumptions || []).map((a) => el("li", {}, a))),
      );
    }
    parts.push(el("p", { class: "muted" }, `Price book ${estimate.price_book_version}, generated ${estimate.generated_at}.`));
    return parts;
  };

  // ---------- the forms ----------

  const fieldError = (form, name, message) => {
    const input = form.elements[name];
    status(message, "bad");
    $("result").hidden = false;
    input.focus();
  };

  // The price form's filters as the paid route's query. Spaces and empty names between commas are dropped.
  const tokenPricesQuery = (form) => {
    const vendor = form.elements.vendor.value.replace(/\s+/g, "").split(",").filter(Boolean).join(",");
    const model = form.elements.model.value.trim();
    if (vendor && (!VENDOR_PATTERN.test(vendor) || vendor.length > 200)) {
      return { problem: ["vendor", "Vendors: names of letters, digits, '.', '_' or '-', separated by commas."] };
    }
    if (model.length > 100) return { problem: ["model", "Model name: at most 100 characters."] };
    const query = new URLSearchParams();
    if (vendor) query.set("vendor", vendor);
    if (model) query.set("model", model);
    if (form.elements.include_stale.checked) query.set("include_stale", "true");
    return { query };
  };

  // ---------- suggestions for the price form (GET /buy/models.json) ----------

  // Vendor suggestions complete the last name after a comma, so a pick keeps the names before it.
  const renderVendorOptions = (form, vendors) => {
    const typed = form.elements.vendor.value;
    const cut = typed.lastIndexOf(",");
    const before = cut < 0 ? "" : typed.slice(0, cut + 1) + (typed.slice(cut + 1).match(/^\s*/) || [""])[0];
    const picked = new Set(typed.slice(0, cut + 1).split(",").map((v) => v.trim().toLowerCase()));
    const options = vendors.filter((v) => !picked.has(v.toLowerCase())).map((v) => el("option", { value: `${before}${v}` }));
    $("vendor-options").replaceChildren(...options);
  };

  const renderHints = (form, hints) => {
    vendorList = hints.vendors;
    renderVendorOptions(form, vendorList);
    $("model-options").replaceChildren(...hints.models.map((m) => el("option", { value: m })));
    form.elements.vendor.placeholder = hints.vendors.slice(0, 2).join(",");
    form.elements.model.placeholder = hints.models[0] || "";
  };

  // Asks the API what the form's filters match. Null when the form is invalid or the API didn't answer.
  const askHints = async (form) => {
    const { query } = tokenPricesQuery(form);
    if (!query) return null;
    const asked = ++hintsAsked;
    try {
      const response = await fetch(`${HINTS}?${query}`, { headers: { Accept: "application/json" } });
      if (!response.ok) return null;
      const hints = await response.json();
      if (asked === hintsAsked) renderHints(form, hints);
      return hints;
    } catch {
      return null;
    }
  };

  const noMatchText = (hints) =>
    `No model in the ${hints.snapshot_date} snapshot matches these filters, so the report would be empty.`;
  const note = (text) => {
    if ($("token-prices-note").textContent !== text) $("token-prices-note").textContent = text;
  };

  // While typing, an answer only clears the warning; it is given when a field is left or the form is sent.
  const refreshHints = async (form, warn) => {
    clearTimeout(hintsTimer);
    const hints = await askHints(form);
    if (!hints) return;
    if (hints.count > 0) note("");
    else if (warn) note(noMatchText(hints));
  };

  const onTokenPrices = async (event) => {
    event.preventDefault();
    if (busy) return;
    const form = event.currentTarget;
    const { query, problem } = tokenPricesQuery(form);
    if (problem) {
      fieldError(form, ...problem);
      return;
    }
    // Check the filters match something before the wallet is asked to sign. Without an answer, buy as before.
    clearTimeout(hintsTimer);
    const hints = await askHints(form);
    if (hints && hints.count === 0) {
      note(noMatchText(hints));
      const vendorPicked = query.has("vendor") && !hints.models.length;
      form.elements[vendorPicked ? "vendor" : query.has("model") ? "model" : "include_stale"].focus();
      return;
    }
    note("");
    const url = `/v1/token-prices${query.toString() ? `?${query}` : ""}`;
    buy(TOKEN_PRICES, url, (headers) => ({ method: "GET", headers: { Accept: "application/json", ...headers } }), renderTokenPrices, (r) => `token-prices-${r.snapshot_date}.json`);
  };

  const onEstimate = (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const whole = (name, low, high, label) => {
      const value = Number(form.elements[name].value);
      if (!Number.isInteger(value) || value < low || value > high) {
        fieldError(form, name, `${label}: a whole number from ${low} to ${high}.`);
        return null;
      }
      return value;
    };
    const teamSize = whole("team_size", 1, 1000, "Developers");
    if (teamSize == null) return;
    const weeks = whole("duration_weeks", 1, 104, "Weeks");
    if (weeks == null) return;
    const body = JSON.stringify({
      team_size: teamSize,
      duration_weeks: weeks,
      billing_model: form.elements.billing_model.value,
      team_plan: { seat_type: form.elements.seat_type.value, billing_cycle: form.elements.billing_cycle.value },
      // Left out when unticked, so the body and the estimate are what they were before the box existed.
      ...(form.elements.usage_profile.checked ? { usage_profile: "vendor_figure" } : {}),
    });
    buy(
      ESTIMATE,
      "/v1/estimate",
      (headers) => ({ method: "POST", headers: { Accept: "application/json", "Content-Type": "application/json", ...headers }, body }),
      renderEstimate,
      (r) => `estimate-${(r.generated_at || "").replace(/[:]/g, "-") || "report"}.json`,
    );
  };

  // ---------- the value form (POST /v1/value) ----------
  //
  // Is AI-assisted development worth it for the team? The developer cost is asked as a cost per hour and the hours
  // worked per month, and the paid route gets their product per month. Both boxes start with a public benchmark,
  // marked as one wherever it shows, and the buyer can replace either. Every money figure in the result comes from
  // the API; the page only divides them by the hourly rate to show them in hours.

  const VALUE = "POST /v1/value";
  const MODES = { same_output: "Same output, fewer developers", same_team: "Same team, more output", same_budget: "Same budget, a team with AI" };
  const LEVELS = { low: "Low", mid: "Mid", high: "High" };
  const MAX_MULTIPLIER = 5;
  const MAX_DEVELOPER_COST = 1000000;
  const MAX_HOURS_PER_MONTH = 744; // 31 days of 24 hours
  const NOT_ESTIMATED = "not_estimated";

  // The default developer cost: public figures for employees in the EU's information and communication sector,
  // 2025. It is not an Espeo rate and not developers' pay alone. fixtures/benchmark/public-labour-cost.json records
  // where each figure comes from, and a test holds this block to that file.
  const BENCHMARK = {
    year: 2025,
    eur_per_hour: 48.2, // Eurostat lc_lci_lev: total labour cost per hour worked, EU27
    usd_per_eur: 1.1299831372549, // ECB reference rate, 2025 average
    usd_per_hour: 54.47, // eur_per_hour times usd_per_eur, to the cent
    thousand_hours: 11210067, // Eurostat nama_10_a10_e: hours worked by employees, EU27
    thousand_employees: 6697.64, // and the employees who worked them
    hours_per_month: 139.5, // thousand_hours / thousand_employees / 12, to a tenth
  };

  const benchmarkNotes = () => ({
    rate: `Public benchmark, not your own figure: €${BENCHMARK.eur_per_hour.toFixed(2)} per hour, the EU average total labour cost per hour worked in information and communication in ${BENCHMARK.year} (Eurostat, table lc_lci_lev), at the ECB's ${BENCHMARK.year} average of $${BENCHMARK.usd_per_eur.toFixed(2)} per euro. It covers the whole sector, not developers alone, and leaves out the cost of offices and equipment.`,
    hours: `The ${BENCHMARK.hours_per_month} hours a month are the EU average for employees in information and communication in ${BENCHMARK.year}: ${(BENCHMARK.thousand_hours / 1e6).toFixed(1)} billion hours worked by ${(BENCHMARK.thousand_employees / 1e3).toFixed(2)} million employees (Eurostat, table nama_10_a10_e).`,
  });

  const monthlyCost = (rate, hours) => Math.round(Number((rate * hours).toPrecision(12)) * 100) / 100; // to the cent

  // The form as the paid route's body, or the first problem as [field name, message]. The API checks the same limits.
  const valueBody = (form) => {
    const number = (name) => {
      const text = String(form.elements[name].value).trim();
      return text === "" ? NaN : Number(text);
    };
    const problem = (name, message) => ({ problem: [name, message] });
    const teamSize = number("team_size");
    if (!Number.isInteger(teamSize) || teamSize < 1 || teamSize > 1000) {
      return problem("team_size", "Developers: a whole number from 1 to 1000.");
    }
    const weeks = number("duration_weeks");
    if (!Number.isInteger(weeks) || weeks < 1 || weeks > 104) return problem("duration_weeks", "Weeks: a whole number from 1 to 104.");
    const rate = number("developer_cost_usd_per_hour");
    if (!(rate > 0)) {
      return problem("developer_cost_usd_per_hour", "Cost of one developer per hour: a number above 0, in USD. The box starts with a public benchmark; type your own figure to replace it.");
    }
    const hours = number("hours_per_month");
    if (!(hours > 0 && hours <= MAX_HOURS_PER_MONTH)) {
      return problem("hours_per_month", `Hours worked per developer per month: a number above 0 and at most ${MAX_HOURS_PER_MONTH}.`);
    }
    const cost = monthlyCost(rate, hours);
    if (!(cost >= 0.01 && cost <= MAX_DEVELOPER_COST)) {
      return problem(
        "developer_cost_usd_per_hour",
        `The cost per hour times the hours gives ${cost.toLocaleString("en-US")} USD per developer per month; it should be at least 0.01 and at most ${MAX_DEVELOPER_COST.toLocaleString("en-US")}.`,
      );
    }
    const kind = form.elements.multiplier_kind.value;
    let multiplier;
    if (kind.startsWith("public_") && kind.slice(7) in LEVELS) {
      multiplier = { source: "public", level: kind.slice(7) };
    } else if (kind === "custom_value") {
      const value = number("multiplier_value");
      if (!(value >= 1 && value <= MAX_MULTIPLIER)) return problem("multiplier_value", `Your multiplier: a number from 1 to ${MAX_MULTIPLIER}.`);
      multiplier = { source: "custom", value };
    } else if (kind === "custom_parts") {
      const percentOfWork = number("share_percent");
      if (!(percentOfWork > 0 && percentOfWork <= 100)) {
        return problem("share_percent", "Share of the work: a number above 0 and up to 100 (percent).");
      }
      const speedup = number("speedup");
      if (!(speedup >= 1 && speedup <= 100)) return problem("speedup", "Speed-up: a number from 1 to 100 (times faster).");
      const share = Number((percentOfWork / 100).toPrecision(12)); // 33.3 percent is 0.333, not 0.33299999999999996
      const implied = 1 / (1 - share + share / speedup);
      // A hair of slack: the API's own arithmetic is exact and has the last word, at no charge.
      if (implied > MAX_MULTIPLIER * (1 + 1e-9)) {
        return problem(
          "share_percent",
          `Share and speed-up give a multiplier of ${implied.toFixed(4)}; it should be at most ${MAX_MULTIPLIER}. Lower the share or the speed-up.`,
        );
      }
      multiplier = { source: "custom", share, speedup };
    } else {
      return problem("multiplier_kind", "Productivity with AI: pick one of the options.");
    }
    const f = form.elements;
    return {
      cost: {
        hourly: rate,
        hours,
        monthly: cost,
        rate_source: rate === BENCHMARK.usd_per_hour ? "benchmark" : "own",
        hours_source: hours === BENCHMARK.hours_per_month ? "benchmark" : "own",
      },
      body: {
        team_size: teamSize,
        duration_weeks: weeks,
        developer_cost_usd_per_month: cost,
        mode: f.mode.value,
        billing_model: f.billing_model.value,
        team_plan: { seat_type: f.seat_type.value, billing_cycle: f.billing_cycle.value },
        multiplier,
      },
    };
  };

  const developerMonths = (value) => Number(value).toLocaleString("en-US", { maximumFractionDigits: 2 });
  const extraOutput = (value) => (value > 0 ? `+${developerMonths(value)}` : value < 0 ? `−${developerMonths(-value)}` : "0");
  const againstBaseline = (saving) => (saving > 0 ? `${money(saving)} less` : saving < 0 ? `${money(-saving)} more` : "no difference");
  const ownTag = () => el("span", { class: "tag own" }, "your own");
  const sourceTag = (source) => (source === "benchmark" ? el("span", { class: "tag bench" }, "public benchmark") : ownTag());
  const hoursText = (value) => Number(value).toLocaleString("en-US", { maximumFractionDigits: 2 });
  const nowrap = (text) => el("span", { class: "nowrap" }, text);
  const facts = (pairs) => el("dl", { class: "facts" }, pairs.flatMap(([term, detail]) => [el("dt", {}, term), el("dd", {}, detail)]));

  const multiplierText = (multiplier) =>
    multiplier.tier === "custom" ? `your own multiplier ${multiplier.value}` : `${multiplier.level} multiplier ${multiplier.value}`;

  // How the buyer's own multiplier was given, from the custom scenario the API returned.
  const ownMultiplierText = (custom) => {
    const parts = custom.multiplier.from_parts;
    if (!parts) return `${custom.multiplier.value}, given directly`;
    return `${custom.multiplier.value}, from AI affecting ${percent(parts.share)} of the work and making it ${parts.speedup}× faster`;
  };

  // `cost` is what the buyer set for the developer cost, from valueBody; the view is the same without it, less the hourly parts.
  const renderValue = (result, cost) => {
    const headline = result.headline;
    const inputs = result.inputs;
    const baseline = result.baseline;
    const scenarios = result.scenarios;
    const selected = scenarios[result.selected];
    const chosen = selected.by_billing_model[headline.billing_model];
    const custom = scenarios.custom;
    const mode = MODES[headline.mode] || headline.mode;

    // The baseline next to the cost with AI, and what the difference is.
    const saving = headline.saving_usd;
    const extra = headline.extra_output_developer_months;
    const parts = [
      el("p", {}, el("strong", {}, result.label)),
      el("div", { class: "compare" }, [
        el(
          "div",
          { class: "panel" },
          el("p", { class: "muted" }, "Without AI"),
          el("p", { class: "headline" }, money(baseline.developer_cost_usd)),
          el("p", { class: "muted" }, `${baseline.developers} developers, as today`),
        ),
        el(
          "div",
          { class: "panel" },
          el("p", { class: "muted" }, "With AI"),
          el("p", { class: "headline" }, money(headline.total_usd)),
          el("p", { class: "muted" }, `${headline.developers} developers, ${BILLING_MODELS[headline.billing_model]}, ${multiplierText(selected.multiplier)}`),
        ),
        el(
          "div",
          { class: "panel" },
          el("p", { class: "muted" }, saving < 0 ? "Extra cost" : "Saving"),
          el("p", { class: "headline" }, money(Math.abs(saving))),
          el("p", { class: "muted" }, extra > 0 ? `and ${developerMonths(extra)} developer-months of extra output` : extra < 0 ? `and ${developerMonths(-extra)} developer-months less output` : "for the same output"),
        ),
      ]),
    ];
    if (headline.billing_model === "team" && chosen.extra_usage === NOT_ESTIMATED) {
      parts.push(
        el("p", {}, el("span", { class: "tag warn" }, "extra usage not estimated"), " On the Team plan, usage beyond the plan's limits is billed as extra usage. This result doesn't estimate it."),
      );
    }
    parts.push(
      el(
        "p",
        { class: "breakeven" },
        el("strong", {}, `Break-even multiplier: ${headline.break_even_multiplier == null ? "none" : headline.break_even_multiplier}. `),
        headline.sentence,
      ),
    );

    // What was asked, with the buyer's own figures marked.
    const multiplierFact =
      inputs.multiplier.source === "custom" && custom
        ? [ownTag(), ` ${ownMultiplierText(custom)}`]
        : `Public evidence, ${inputs.multiplier.level} level`;
    parts.push(
      el("h3", {}, "What you asked for"),
      facts([
        ["Team", `${inputs.team_size} developers for ${result.period.weeks} weeks (${result.period.months} months)`],
        ...(cost
          ? [
              ["Cost per developer-hour", [`${money(cost.hourly)} `, sourceTag(cost.rate_source)]],
              ["Hours per developer per month", [`${hoursText(cost.hours)} `, sourceTag(cost.hours_source)]],
            ]
          : []),
        ["Cost of one developer", `${money(inputs.developer_cost_usd_per_month)} per month`],
        ["Compare", mode],
        ["Productivity with AI", multiplierFact],
      ]),
    );

    // Low, mid and high (and the buyer's own), under the headline billing model, with the baseline first.
    const levels = Object.keys(LEVELS).map((level) => ({ name: LEVELS[level], key: level }));
    if (custom) levels.push({ name: "Custom", key: "custom" });
    parts.push(
      el("h3", {}, "Low, mid and high"),
      el(
        "p",
        { class: "muted" },
        `Cost with AI under the ${BILLING_MODELS[headline.billing_model]}. Pick another headline figure to see another. Output is in developer-months; the figure in brackets is the extra over the team without AI.`,
      ),
      table(
        ["Scenario", "Multiplier", "Developers", "Total cost", "Against no AI", "Output, developer-months"],
        [
          { cells: [nowrap("Without AI"), "—", baseline.developers, money(baseline.developer_cost_usd), "—", developerMonths(baseline.output_developer_months)] },
          ...levels.map(({ name, key }) => {
            const scenario = scenarios[key];
            const cost = scenario.by_billing_model[headline.billing_model];
            return {
              picked: key === result.selected,
              cells: [
                key === "custom" ? [nowrap(name), ownTag()] : nowrap(name),
                scenario.multiplier.value,
                cost.developers,
                money(cost.total_usd),
                againstBaseline(cost.saving_usd),
                `${developerMonths(cost.output_developer_months)}${cost.extra_output_developer_months ? ` (${extraOutput(cost.extra_output_developer_months)})` : ""}`,
              ],
            };
          }),
        ],
        [1, 2, 3, 4, 5],
      ),
    );

    // The selected multiplier under each billing model, with its break-even.
    const byBilling = selected.by_billing_model;
    parts.push(
      el("h3", {}, `Cost with AI under each billing model, at ${result.selected === "custom" ? "your own" : `the ${result.selected}`} multiplier`),
      table(
        ["Billing model", "Developers", "AI cost", "Total cost", "Against no AI", "Break-even multiplier"],
        Object.keys(BILLING_MODELS)
          .filter((model) => model in byBilling)
          .map((model) => {
            const cost = byBilling[model];
            const even = (result.break_even[model] || {}).multiplier;
            return {
              picked: model === headline.billing_model,
              cells: [
                [el("div", {}, BILLING_MODELS[model]), cost.extra_usage === NOT_ESTIMATED ? el("div", {}, el("span", { class: "tag warn" }, "extra usage not estimated")) : null],
                cost.developers,
                [money(cost.ai_cost_usd), el("br"), el("span", { class: "muted" }, `seats ${money(cost.seats_usd)}, tokens ${money(cost.usage_usd)}`)],
                money(cost.total_usd),
                againstBaseline(cost.saving_usd),
                even == null ? "none pays" : even,
              ],
            };
          }),
        [1, 2, 3, 4, 5],
      ),
    );

    // The AI cost per developer against the hourly rate: how many hours of a developer's time it equals.
    if (cost) {
      const months = result.period.months;
      const perDeveloper = (model) => (byBilling[model].developers > 0 ? byBilling[model].ai_cost_usd / months / byBilling[model].developers : null);
      const asHours = (model) => (perDeveloper(model) == null ? null : perDeveloper(model) / cost.hourly);
      const headlineHours = asHours(headline.billing_model);
      parts.push(el("h3", {}, "Against the hourly rate"));
      if (headlineHours != null) {
        parts.push(
          el(
            "p",
            {},
            `At ${money(cost.hourly)} an hour, the AI for each developer costs as much as ${hoursText(headlineHours)} hours of developer time a month (${BILLING_MODELS[headline.billing_model]}, ${multiplierText(selected.multiplier)}). That is ${percent(headlineHours / cost.hours)} of the ${hoursText(cost.hours)} hours a developer works in a month.`,
          ),
        );
      }
      parts.push(
        table(
          ["Billing model", "AI cost per developer per month", "Equal to developer-hours", "Share of a month's hours"],
          Object.keys(BILLING_MODELS)
            .filter((model) => model in byBilling)
            .map((model) => ({
              picked: model === headline.billing_model,
              cells: [
                [el("div", {}, BILLING_MODELS[model]), byBilling[model].extra_usage === NOT_ESTIMATED ? el("div", {}, el("span", { class: "tag warn" }, "extra usage not estimated")) : null],
                perDeveloper(model) == null ? "—" : money(Math.round(perDeveloper(model) * 100) / 100), // to the cent
                asHours(model) == null ? "—" : `${hoursText(asHours(model))} hours`,
                asHours(model) == null ? "—" : percent(asHours(model) / cost.hours),
              ],
            })),
          [1, 2, 3],
        ),
      );
    }

    // Where the figures come from.
    const notes = benchmarkNotes();
    parts.push(
      el("h3", {}, "Where the figures come from"),
      facts([
        ...(cost && cost.rate_source === "benchmark" ? [["Cost per developer-hour", notes.rate]] : []),
        ...(cost && cost.hours_source === "benchmark" ? [["Hours per month", notes.hours]] : []),
        [
          "Evidence tier",
          result.evidence_tier === "custom"
            ? "Custom: the headline multiplier is your own. Low, mid and high are public."
            : "Public: the multiplier comes from published studies.",
        ],
        ["Evidence version", result.evidence_version],
        ["Price book version", result.price_book_version],
        ["Seat prices checked on", result.seat_prices_verified_on],
      ]),
    );
    const leftOut = (result.assumptions || {}).notes || [];
    if (leftOut.length) parts.push(el("h3", {}, "What this leaves out"), el("ul", {}, leftOut.map((n) => el("li", {}, n))));
    parts.push(el("p", { class: "muted" }, `Generated ${result.generated_at}.`));
    return parts;
  };

  // Both cost boxes start with the public benchmark; the notes say where it comes from.
  const applyBenchmark = (form) => {
    form.elements.developer_cost_usd_per_hour.value = String(BENCHMARK.usd_per_hour);
    form.elements.hours_per_month.value = String(BENCHMARK.hours_per_month);
  };

  // What the two boxes come to per developer per month, shown as the buyer types.
  const monthlyLine = (form) => {
    const rate = Number(String(form.elements.developer_cost_usd_per_hour.value).trim() || NaN);
    const hours = Number(String(form.elements.hours_per_month.value).trim() || NaN);
    if (!(rate > 0 && hours > 0)) return "";
    return `That comes to ${money(monthlyCost(rate, hours))} per developer per month, which is what the paid call sends.`;
  };

  // The multiplier fields that apply to the picked kind show; the others hide.
  const syncOwnFields = (form) => {
    for (const node of form.querySelectorAll("[data-own]")) node.hidden = node.dataset.own !== form.elements.multiplier_kind.value;
  };

  const onValue = (event) => {
    event.preventDefault();
    if (busy) return;
    const form = event.currentTarget;
    const { body, cost, problem } = valueBody(form);
    if (problem) {
      $("value-note").textContent = problem[1];
      form.elements[problem[0]].focus();
      return;
    }
    $("value-note").textContent = "";
    const json = JSON.stringify(body);
    buy(
      VALUE,
      "/v1/value",
      (headers) => ({ method: "POST", headers: { Accept: "application/json", "Content-Type": "application/json", ...headers }, body: json }),
      (data) => renderValue(data, cost),
      (r) => `value-${(r.generated_at || "").replace(/[:]/g, "-") || "result"}.json`,
    );
  };

  const download = () => {
    if (!lastReport) return;
    const blob = new Blob([`${JSON.stringify(lastReport.data, null, 2)}\n`], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const anchor = el("a", { href: url, download: lastReport.filename });
    document.body.append(anchor);
    anchor.click();
    anchor.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  // ---------- start ----------

  const start = async () => {
    const priceForm = $("token-prices-form");
    priceForm.addEventListener("submit", onTokenPrices);
    priceForm.elements.vendor.addEventListener("input", () => renderVendorOptions(priceForm, vendorList));
    priceForm.addEventListener("input", () => {
      clearTimeout(hintsTimer);
      hintsTimer = setTimeout(() => refreshHints(priceForm, false), 250);
    });
    priceForm.addEventListener("change", () => refreshHints(priceForm, true));
    refreshHints(priceForm, false);
    $("estimate-form").addEventListener("submit", onEstimate);
    const valueForm = $("value-form");
    valueForm.addEventListener("submit", onValue);
    applyBenchmark(valueForm);
    const notes = benchmarkNotes();
    $("value-benchmark").textContent = `${notes.rate} ${notes.hours}`;
    $("value-monthly").textContent = monthlyLine(valueForm);
    valueForm.addEventListener("input", () => {
      $("value-note").textContent = "";
      $("value-monthly").textContent = monthlyLine(valueForm);
    });
    valueForm.elements.multiplier_kind.addEventListener("change", () => syncOwnFields(valueForm));
    syncOwnFields(valueForm);
    $("download").addEventListener("click", download);
    $("connect").addEventListener("click", () => {
      connect().catch((error) => walletStatus(walletError(error), "bad"));
    });
    window.dispatchEvent(new Event("eip6963:requestProvider"));
    renderWalletChoice();

    try {
      const response = await fetch("/v1/meta", { headers: { Accept: "application/json" } });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      meta = await response.json();
    } catch (error) {
      walletStatus(`The API's price list didn't load (${error.message}). Reload the page to try again.`, "bad");
      lockForms(true);
      $("connect").disabled = true;
      return;
    }
    if (meta.network !== CHAIN.caip) {
      walletStatus(`This page pays on ${CHAIN.name} only, but the API runs on ${meta.network}.`, "bad");
      lockForms(true);
      $("connect").disabled = true;
      return;
    }
    for (const node of document.querySelectorAll("[data-route]")) {
      const r = route(node.dataset.route);
      node.textContent = r ? usdcText(r.amount) : "unavailable";
      const button = node.closest("form").querySelector("button[type=submit]");
      if (r) button.textContent = `${button.dataset.label}: ${usdcText(r.amount)}`;
      else button.disabled = true;
    }
    if (!pickProvider()) {
      // Wallets announce themselves right after the page asks; give them a moment before saying none is here.
      setTimeout(() => {
        if (!pickProvider()) noWallet();
      }, 600);
    }
  };

  // tests/buy_view.mjs runs the value form's functions in Node, with no page around them. A browser has no `module`.
  if (typeof module === "object" && module && module.exports) {
    module.exports = {
      valueBody,
      renderValue,
      applyBenchmark,
      benchmarkNotes,
      monthlyLine,
      BENCHMARK,
      failureMessage,
      signingWindowProblem,
      unknownChain,
    };
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
