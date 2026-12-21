import http from 'k6/http'
import {check} from 'k6'
import exec from 'k6/execution'
export const options={summaryTrendStats:['med','p(95)','p(99)','max'],thresholds:{checks:['rate==1']}}
export default function(){
 const body=JSON.stringify({event_key:'load-'+exec.scenario.iterationInTest,entity_id:'5821',occurred_at:'2026-01-01T10:00:00Z',amount:'184000',currency:'RUB'})
 check(http.post(__ENV.URL,body,{headers:{'Content-Type':'application/json'}}),{'created':r=>r.status===201})
}
export function handleSummary(data){return {stdout:JSON.stringify(data.metrics)}}
