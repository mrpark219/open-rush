import execution from 'k6/execution';
import {Counter, Trend} from 'k6/metrics';
import {positiveInteger, post} from './requests.js';

const rate = positiveInteger(__ENV.RATE, 'RATE');
const seconds = positiveInteger(__ENV.DURATION_SECONDS, 'DURATION_SECONDS');
const vus = positiveInteger(__ENV.VUS, 'VUS');
const arrivals = new Counter('registration_arrivals');
const accepted = new Counter('registration_accepted');
const full = new Counter('registration_full');
const failed = new Counter('registration_failed');
const acceptedLatency = new Trend('registration_accepted_ms', true);

export const options = {
    scenarios: {
        register: {
            executor: 'constant-arrival-rate',
            rate,
            timeUnit: '1s',
            duration: `${seconds}s`,
            preAllocatedVUs: vus,
            gracefulStop: '3s',
        },
    },
    summaryTrendStats: ['avg', 'p(95)', 'p(99)', 'max'],
};

export default function () {
    const userId = execution.scenario.iterationInTest + 1;
    if (userId > rate * seconds) {
        return;
    }

    arrivals.add(1);
    const response = post('/reservation-queue', {userId}, {timeout: '1s'});
    if (response.status === 200 && response.json('ticketId')) {
        accepted.add(1);
        acceptedLatency.add(response.timings.duration);
    } else if (response.status === 429 && response.json('code') === 'QUEUE_FULL') {
        full.add(1);
    } else {
        failed.add(1);
    }
}

export function handleSummary(data) {
    return {[__ENV.SUMMARY]: JSON.stringify(data, null, 2)};
}
