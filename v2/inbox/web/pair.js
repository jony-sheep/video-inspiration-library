(async () => {
  const code = location.hash.slice(1);
  history.replaceState(null, "", "/start");
  try {
    const result = await fetch("/start", {method: "POST", body: JSON.stringify({code})});
    if (!result.ok) throw new Error();
    sessionStorage.setItem("inbox.token", (await result.json()).token);
    location.replace("/");
  } catch {
    document.querySelector("p").textContent = "本机配对已过期，请重新启动收件箱。";
  }
})();
