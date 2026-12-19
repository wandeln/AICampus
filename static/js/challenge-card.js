// Challenge card (points bar, course average, percentile) — shared by the
// student task list and the dashboard. Provides only the content; the
// clickable frame (apply filter or link to the course) is built by the page.
function challengeCardBody(c, subtitle = '') {
  const esc = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  const pct = c.percentage || 0;
  let barColor = 'bg-gray-300';
  if (pct >= 80) barColor = 'bg-green-500';
  else if (pct >= 50) barColor = 'bg-yellow-500';
  else if (pct > 0) barColor = 'bg-orange-500';
  let ptsColor = 'text-gray-500';
  if (c.max_points > 0) {
    if (pct >= 80) ptsColor = 'text-green-600';
    else if (pct >= 50) ptsColor = 'text-yellow-600';
    else if (c.total_points > 0) ptsColor = 'text-orange-600';
    else ptsColor = 'text-red-600';
  }
  return `
    <div class="flex items-center justify-between gap-2 text-sm">
      <span class="min-w-0 truncate"><span class="font-semibold text-gray-700">${esc(c.name)}</span>${subtitle ? ` <span class="text-xs text-gray-400">· ${esc(subtitle)}</span>` : ''}</span>
      <span class="shrink-0 font-bold ${ptsColor}">${c.total_points} / ${c.max_points} <span class="text-xs font-normal text-gray-400">(${pct}%)</span></span>
    </div>
    <div class="mt-1 bg-gray-200 rounded-full h-2.5">
      <div class="${barColor} h-2.5 rounded-full transition-all" style="width: ${pct}%; max-width:100%"></div>
    </div>
    <div class="flex justify-between text-xs text-gray-500 mt-1">
      <span><span class="text-gray-400">${_("Course avg")}: </span><span class="font-medium">${c.group_avg} / ${c.max_points}</span></span>
      <span><span class="text-gray-400">${_("Percentile")}: </span><span class="font-medium">${c.course_percentile}%</span></span>
    </div>`;
}
