/* Shared escaping and URL checks for the workbench scripts. No external resources. */
"use strict";

const TECommon = (() => {
  const escape = value => String(value ?? "").replace(/[&<>"']/g, ch => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[ch]));
  // Only plain http(s) links without embedded credentials are rendered as links.
  const safeUrl = value => {
    try {
      const url = new URL(value);
      return ["https:","http:"].includes(url.protocol) && !url.username && !url.password ? url.href : "";
    } catch { return ""; }
  };
  const api = {escape, safeUrl};
  if (typeof window !== "undefined") window.TECommon = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  return api;
})();
