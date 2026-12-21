"""Eligibility is based on evidence at measurement, never later assurances."""
from policies import inspection_eligible,timestamp,METRICS

def failing_values(sample,thresholds):
    failed=[]
    for metric,reading in sample.get('measurements',{}).items():
        criteria=thresholds.get(metric,{})
        value=reading.get('value')
        if value is None:continue
        if (criteria.get('min') is not None and value<criteria['min']) or (criteria.get('max') is not None and value>criteria['max']):failed.append(metric)
    return failed

def waiting_for_criteria(offending,thresholds):
    return any(not thresholds.get(m) or all(thresholds[m].get(b) is None for b in ('min','max')) for m in offending)

def evaluate_incident(incident,sample,thresholds,*,max_age_seconds,now):
    state=dict(incident);state['status']='open'
    offending=set(incident.get('offending',[]))|set(failing_values(sample,thresholds))
    state['offending']=sorted(offending)
    state['waiting_for_criteria']=waiting_for_criteria(offending,thresholds)
    eligible=inspection_eligible(sample,incident_opened=timestamp(incident['opened_at']),system_changed=timestamp(incident['system_changed_at']),max_age_seconds=max_age_seconds,now=now)
    if incident.get('needs_recheck_after') and timestamp(sample['measured_at'])<=timestamp(incident['needs_recheck_after']):eligible=False
    if eligible and not state['waiting_for_criteria'] and not failing_values(sample,thresholds):state['status']='closed'
    return state
