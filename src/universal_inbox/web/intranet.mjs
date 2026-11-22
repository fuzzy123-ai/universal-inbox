const loginForm = document.getElementById("inbox-login-form");
if (loginForm) {
  const password = document.getElementById("inbox-password");
  const retry = Boolean(loginForm.previousElementSibling?.textContent.trim());
  let submitted = false;
  let autofillWatch;

  function submitFilledPassword() {
    if (!submitted && loginForm.reportValidity()) loginForm.requestSubmit();
  }

  loginForm.addEventListener("submit", event => {
    if (submitted) event.preventDefault();
    submitted = true;
    clearInterval(autofillWatch);
  });

  // Autofill can occur after the page loads without firing an input event.
  const checkAutofill = () => {
    if (password.value && password.matches(":autofill")) submitFilledPassword();
  };
  if (!retry) {
    autofillWatch = setInterval(checkAutofill, 250);
    window.addEventListener("pagehide", () => clearInterval(autofillWatch), {once: true});
    checkAutofill();
  }
  password.addEventListener("input", event => {
    if (event.inputType === "insertFromPaste" && password.value.length >= 15) submitFilledPassword();
  });
}
