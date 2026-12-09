  function booStart() {
    var btns = document.querySelectorAll(".rail-btn[data-view]");
    var collectBtn = document.getElementById("btn-collect");
    var syncBtn = document.getElementById("btn-sync");
    var i;
    for (i = 0; i < btns.length; i++) {
      (function (btn) {
        btn.addEventListener("click", function () {
          switchView(btn.getAttribute("data-view"));
        });
      })(btns[i]);
    }
    if (collectBtn) {
      collectBtn.addEventListener("click", function () {
        apiPost("/collect", {});
      });
    }
    if (syncBtn) {
      syncBtn.addEventListener("click", function () {
        apiPost("/sync", { action: "now" });
      });
    }
    palBind();
    syncShell();
    switchView("home");
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", booStart);
  } else {
    booStart();
  }
