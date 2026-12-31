"use strict";
// Added to prtrail's UI inside the desktop app: a New review button, and no terminal instructions.
(function () {
  const style = document.createElement("style");
  style.textContent = ".howto{display:none!important}.topbar-row .desktop-new{flex:none}";
  document.head.append(style);
  function tidy() {
    const row = document.querySelector(".topbar-row");
    if (row && !row.querySelector(".desktop-new")) {
      const a = document.createElement("a");
      a.className = "btn sm desktop-new";
      a.href = "/desktop";
      a.textContent = "New review";
      row.append(a);
    }
    const empty = document.querySelector(".empty p");
    if (empty && /from your terminal/.test(empty.textContent)) empty.textContent = "Press New review to start one, or open the demo from there.";
  }
  new MutationObserver(tidy).observe(document.documentElement, { childList: true, subtree: true });
  tidy();
})();
