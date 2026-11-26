// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Mykhailo Zvir
//
// Google Apps Script sample: copies the summary of the console's JSON API into a Google Sheet.
// UNTESTED: written from the public Apps Script documentation, never run in a Google account.
// It only reads; it needs a console the script can reach over HTTPS (the demo, or yours behind a login proxy).
// Setup: Extensions > Apps Script, paste, set BASE in Project Settings > Script properties, run refresh() once
// to grant access, then add a time-driven trigger.

function refresh() {
  var base = PropertiesService.getScriptProperties().getProperty('BASE');
  if (!base) throw new Error('Set the script property BASE, e.g. https://totals.example');
  var summary = fetchJson_(base + '/api/summary');
  var questions = fetchJson_(base + '/api/questions');
  var alerts = fetchJson_(base + '/api/alerts');
  if (summary.difference !== '0.00') throw new Error('The books do not tie: ' + summary.difference);

  // amounts stay text until the sheet formats them, so no cent is lost on the way
  write_('Bridge', [['Step', 'EUR']].concat(summary.bridge));
  write_('Questions', [['Key', 'Where', 'Reason', 'Question', 'EUR', 'Answers']].concat(
    questions.map(function (q) { return [q.key, q.leg, q.reason, safe_(q.question), q.eur, q.answers]; })));
  write_('Alerts', [['Alert', 'Severity', 'EUR', 'The number means', 'Lines']].concat(
    alerts.map(function (a) { return [safe_(a.title), a.severity, a.cost_eur, a.means, a.lines]; })));
}

function fetchJson_(url) {
  var r = UrlFetchApp.fetch(url, { muteHttpExceptions: true });
  if (r.getResponseCode() !== 200) throw new Error(url + ' answered ' + r.getResponseCode());
  return JSON.parse(r.getContentText());
}

// a text that starts like a formula must not become one
function safe_(text) {
  return /^[=+\-@]/.test(text) ? "'" + text : text;
}

function write_(name, rows) {
  var book = SpreadsheetApp.getActive();
  var sheet = book.getSheetByName(name) || book.insertSheet(name);
  sheet.clearContents();
  sheet.getRange(1, 1, rows.length, rows[0].length).setValues(rows);
  sheet.setFrozenRows(1);
}
