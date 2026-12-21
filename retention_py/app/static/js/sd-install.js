// SafeData as an installable app (app/routes/installable.py).
// Registers the service worker, and shows "Install the app" where the browser offers it.
// On iPhone and iPad, Safari has no install prompt, so a short hint takes its place.
(function () {
  'use strict';
  var base = '';

  if ('serviceWorker' in navigator && window.isSecureContext) {
    window.addEventListener('load', function () {
      navigator.serviceWorker.register(base + '/sw.js', { scope: base + '/' }).catch(function () {});
    });
  }

  var installed = window.matchMedia('(display-mode: standalone)').matches || window.navigator.standalone === true;
  var deferred = null;

  function show(selector) {
    document.querySelectorAll(selector).forEach(function (el) { el.hidden = false; });
  }
  function hide(selector) {
    document.querySelectorAll(selector).forEach(function (el) { el.hidden = true; });
  }

  window.addEventListener('beforeinstallprompt', function (event) {
    event.preventDefault();
    deferred = event;
    if (!installed) show('[data-sd-install]');
  });

  window.addEventListener('appinstalled', function () {
    deferred = null;
    hide('[data-sd-install]');
    hide('[data-sd-install-ios]');
  });

  document.addEventListener('click', function (event) {
    var button = event.target.closest && event.target.closest('[data-sd-install]');
    if (!button || !deferred) return;
    deferred.prompt();
    var done = function () {
      deferred = null;
      hide('[data-sd-install]');
    };
    deferred.userChoice.then(done, done);
  });

  document.addEventListener('DOMContentLoaded', function () {
    var ios = /iphone|ipad|ipod/i.test(navigator.userAgent) ||
      (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
    if (ios && !installed) show('[data-sd-install-ios]');
  });
})();
