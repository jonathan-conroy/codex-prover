function buttonPending(button) {
  if (!button) return;
  clearTimeout(button.feedbackTimer);
  button.dataset.idleLabel ||= button.innerText || button.textContent;
  button.dataset.idleHTML ||= button.innerHTML;
  button.textContent = button.dataset.idleLabel + '…';
  button.classList.remove('is-done','is-error');
  button.classList.add('is-pending');
  button.disabled = true;
  button.setAttribute('aria-busy','true');
}
function buttonDone(button, success) {
  if (!button) return;
  button.classList.remove('is-pending');
  button.classList.add(success ? 'is-done' : 'is-error');
  button.textContent = button.dataset.idleLabel + (success ? ' ✓' : '');
  button.disabled = false;
  button.removeAttribute('aria-busy');
  button.feedbackTimer = setTimeout(() => {
    button.innerHTML = button.dataset.idleHTML;
    button.classList.remove('is-done','is-error');
  }, 1200);
}
document.addEventListener('submit', event => {
  if (event.defaultPrevented) return;
  buttonPending(event.submitter || event.target.querySelector('button[type=submit],button:not([type])'));
});
window.addEventListener('pageshow', () => document.querySelectorAll('.is-pending').forEach(button => buttonDone(button,true)));
