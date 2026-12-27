// The part of a job URL that stays in the address bar during the whole application ("Cloud-Engineer_R123" in
// https://t.wd5.myworkdayjobs.com/en-US/Site/job/Denver/Cloud-Engineer_R123/apply/applyManually, "jobs/4412" on Greenhouse).
// run.mjs finds a job's tab with it when the tab lost its window.name (never by host alone: several tenants/jobs open).
export function jobKey(u) {
  const segs = (u || '').split(/[?#]/)[0].replace(/\/+$/, '').split('/').slice(3).filter(Boolean);
  while (segs.length && /^(apply|applymanually|application|autofillwithresume|usemylastapplication)$/i.test(segs[segs.length - 1])) segs.pop();
  if (!segs.length) return '';
  const last = segs[segs.length - 1];
  return last.length >= 8 || segs.length < 2 ? last : segs.slice(-2).join('/');
}
