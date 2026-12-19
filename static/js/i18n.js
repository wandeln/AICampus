/**
 * UI translations in the browser (see services/i18n.py, docs/LLM-plans/i18n.md).
 *
 *   _("Save")                          → "Speichern" (German UI)
 *   _c("Figure")                       → label in the COURSE language
 *   _('{n} of {m} points', {n: 3, m: 5})
 *
 * Key = English text; window.I18N comes from /i18n/<lang>.js. Missing
 * translation → English text. Plural entries ({one, other, …}) are chosen
 * via Intl.PluralRules with the argument `n`.
 */
(function () {
  function translator(data) {
    const plural = new Intl.PluralRules(data.lang);
    return function (key, args) {
      let value = data.dict[key] ?? key;
      if (typeof value === 'object') {
        value = value[plural.select(args && args.n)] ?? value.other ?? key;
      }
      if (args) value = value.replace(/\{(\w+)\}/g, (m, k) => (k in args ? args[k] : m));
      return value;
    };
  }
  const ui = window.I18N || { lang: 'en', dict: {} };
  const course = window.I18N_COURSE || ui;

  window.uiLang = ui.lang;
  window.courseLang = course.lang;
  window._ = translator(ui);
  // Course CONTENT labels (figure/equation prefixes, box titles, …) → course language
  window._c = translator(course);

  // Switch the UI language (account + cookie) and reload the page.
  window.setUiLanguage = async function (lang) {
    const res = await fetch('/api/ui-language', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ lang }),
    });
    if (res.ok) location.reload();
  };
})();
