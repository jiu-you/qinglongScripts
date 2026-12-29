const fs = require('node:fs');
const { CronExpressionParser } = require(require.resolve('cron-parser', { paths: [process.env.QL_DIR || '/ql'] }));
const { anchor, end, rules } = JSON.parse(fs.readFileSync(0, 'utf8'));
const slots = [];
for (const [id, schedule] of rules) {
  const cron = CronExpressionParser.parse(schedule, { tz: 'Asia/Shanghai', currentDate: new Date(anchor - 1), endDate: new Date(end - 1) });
  while (cron.hasNext()) {
    slots.push([id, cron.next().getTime()]);
    if (slots.length > 2000) throw new Error('Too many scheduled runs');
  }
}
process.stdout.write(JSON.stringify(slots));
