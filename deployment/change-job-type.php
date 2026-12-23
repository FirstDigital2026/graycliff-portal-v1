<?php
/** Graycliff job category editing for office accounts and dispatch leads. */
if (!defined('ABSPATH')) exit;

function fdgc_job_on_call($portal, $market) {
    $schedule = $portal::sheet($portal::rotation_sheet(), true);
    $now = (new DateTimeImmutable('now', new DateTimeZone('America/New_York')))->format('Y-m-d\TH:i');
    $current = [];
    foreach ($schedule['rows'] ?? [] as $row) {
        $values = $portal::values($row, $schedule);
        if (($values['Area'] ?? '') === $market && !empty($values['Start Date'])
            && $values['Start Date'] <= $now && ($values['End Date'] ?? '') > $now) $current[] = $values;
    }
    if (count($current) !== 1 || ($current[0]['Not On Call'] ?? '') === 'Yes' || empty($current[0]['Email'])) return null;
    $matches = array_values(array_filter($portal::technician_roster(), function ($p) use ($current) {
        return !empty($p['enabled']) && strcasecmp($p['email'] ?? '', $current[0]['Email']) === 0;
    }));
    return count($matches) === 1 ? $matches[0] : null;
}

function fdgc_change_job_type_ajax() {
    $op = $_POST['op'] ?? '';
    if (!in_array($op, ['change_job_type','job_on_call'], true)) return;
    $portal = 'FDGC_Live_Operations';
    if (!class_exists($portal) || !$portal::can_dispatch() || ($_POST['workspace'] ?? '') === 'customer') {
        wp_send_json_error(['message' => 'Office or lead technician access required.'], 403);
        return;
    }
    $portal::check_app_nonce();
    nocache_headers();
    $key = sanitize_text_field(wp_unslash($_POST['key'] ?? ''));
    $type = sanitize_text_field(wp_unslash($_POST['type'] ?? ''));
    $version = sanitize_text_field(wp_unslash($_POST['version'] ?? ''));
    $labels = ['Standard' => 'Regular', 'Outage' => 'Emergency', 'CRQ' => 'CRQ / nighttime maintenance', 'Project' => 'Project'];
    $handoff = sanitize_text_field(wp_unslash($_POST['onCall'] ?? ''));
    $lock = null;
    $error = '';
    $result = '';
    try {
        if (!preg_match('/^(florence|columbia):[0-9]+$/D', $key) || ($op === 'change_job_type' && !isset($labels[$type]))) {
            throw new RuntimeException('Choose a job type on the active board.');
        }
        if ($op === 'job_on_call') {
            [, , $job] = $portal::context($key);
            $person = fdgc_job_on_call($portal, $job['market']);
            wp_send_json_success(['onCall'=>$person ? ['id'=>(string)$person['id'], 'name'=>$person['name']] : null]);
            return;
        }
        $lock = $portal::lock();
        [$sheet, $row, $job] = $portal::context($key);
        if ($job['source'] === 'history' || in_array($job['status'], ['Field complete', 'Billed', 'Canceled'], true) || !empty($job['billingSubmitted'])) {
            throw new RuntimeException('Finished and canceled jobs are read-only.');
        }
        $assigned = null;
        $transfer = null;
        if ($handoff !== '') {
            if ($type !== 'Outage') throw new RuntimeException('On-call handoff is available for emergencies.');
            $onCall = fdgc_job_on_call($portal, $job['market']);
            if (!$onCall || (string)$onCall['id'] !== $handoff || !($assigned = $portal::person($onCall['id']))) {
                throw new RuntimeException('The on-call technician changed or is unavailable. Reopen the form to check coverage.');
            }
        }
        if ($job['type'] === $type && (!$assigned || strcasecmp($job['owner'] ?? '',$assigned->user_email) === 0)) {
            $result = 'Job type is already '.$labels[$type].'.';
            if ($assigned) $result .= ' Already assigned to '.$assigned->display_name.'.';
        } else {
            if ($version !== $job['updatedAt']) {
                throw new RuntimeException('This job changed. Reopen it before saving the job type.');
            }
            $values = [
                'Portal Job Type' => $type,
                'Portal Job Type Audit' => wp_json_encode(['from' => $job['type'], 'to' => $type,
                    'by' => $portal::actor()->user_email, 'at' => current_time('c')]),
            ];
            $existing = $portal::values($row, $sheet);
            if ($type === 'Outage' && empty($existing['Portal Incident ID'])) {
                $values['Portal Incident ID'] = 'EV-'.strtoupper(substr(hash('sha256', $key), 0, 12));
            }
            if ($assigned) {
                $transfer = $portal::reassignment_record($job,$assigned,wp_unslash($_POST['handoffReason'] ?? 'Emergency handoff to the current on-call technician.'));
                if ($transfer) {
                    $values['Portal Claimed By'] = $assigned->user_email;
                    $values['Assigned Technician'] = $assigned->display_name;
                    $values['Portal Assigned At'] = current_time('c');
                    $values['Portal Reassignment Audit'] = wp_json_encode($transfer);
                    if ($job['status'] === 'Available') $values['Status'] = 'Assigned';
                }
            }
            if ($type === 'Project') $values['Portal Project Setup Review'] = 'Project setup is pending.';
            $sheet = $portal::ensure_columns($sheet, array_keys($values));
            $portal::update_row($sheet, $row, $values);
            $result = 'Job type changed to '.$labels[$type].'.';
            if ($assigned) {
                $result .= ' Assigned to '.$assigned->display_name.'.';
                try {
                    $emergency = array_merge($job, ['type'=>'Outage', 'notificationTitle'=>'First Digital · Emergency assignment']);
                    $result .= ' '.$portal::push_assignment($assigned->ID,$emergency);
                } catch (Throwable $e) {
                    $result .= ' Assignment saved. Phone notification could not be confirmed.';
                }
            }
            if ($type === 'Project') {
                try {
                    [$projectSheet, $projectRow, $project] = $portal::context($key);
                    $portal::project_provision($projectSheet, $projectRow, $project);
                    $portal::update_row($sheet, $row, ['Portal Project Setup Review' => '']);
                } catch (Throwable $e) {
                    $result .= ' The office can retry the project sheet setup from the job.';
                }
            }
        }
    } catch (Throwable $e) {
        $error = $e->getMessage();
    } finally {
        if ($lock) $portal::unlock($lock);
    }
    if ($error) wp_send_json_error(['message' => $error], 400);
    else wp_send_json_success(['message' => $result]);
}

function fdgc_office_attention_ajax() {
    if (($_POST['op'] ?? '') !== 'office_attention') return;
    $portal = 'FDGC_Live_Operations';
    if (!class_exists($portal) || !$portal::can_dispatch() || ($_POST['workspace'] ?? '') === 'customer') {
        wp_send_json_error(['message'=>'Office or lead technician access required.'],403);
        return;
    }
    $portal::check_app_nonce();
    nocache_headers();
    $role = $portal::access() === 'office' ? 'office' : 'lead';
    $action = sanitize_key(wp_unslash($_POST['attentionAction'] ?? ''));
    $payload = ['action'=>$action,'role'=>$role];
    try {
        if (in_array($action,['billing_list','billing_inspect','billing_recheck'],true)) {
            if ($role !== 'office') throw new RuntimeException('Office access is required for billing review.');
            $payload['messageKey'] = sanitize_text_field(wp_unslash($_POST['messageKey'] ?? ''));
        } elseif ($action === 'review_alert') {
            $key = sanitize_text_field(wp_unslash($_POST['messageKey'] ?? ''));
            $review = class_exists('FDGC_Review_Workspace') ? FDGC_Review_Workspace::intake() : [];
            if (!in_array($key,array_column($review['items'] ?? [],'messageKey'),true)) throw new RuntimeException('This assignment is no longer awaiting review.');
            $payload['messageKey'] = $key;
        } else {
            if (!in_array($action,['status','reconcile','retry','alert_reconcile'],true)) throw new RuntimeException('Choose an available office action.');
            if ($action === 'retry' && $role !== 'office') throw new RuntimeException('Office access is required to retry customer mail.');
            [$sheet,$row,$job] = $portal::context(sanitize_text_field(wp_unslash($_POST['key'] ?? '')));
            if ($action === 'retry' && $job['source'] === 'history') throw new RuntimeException('Archived jobs are read-only.');
            $payload['jobKey'] = $job['key'];
            $payload['messageKey'] = $portal::values($row,$sheet)['Portal Intake Key'] ?? '';
        }
        $path = '/api/portal/office-attention';
        $body = wp_json_encode($payload);
        $time = (string)time();
        $settings = get_option('fdcp_settings',[]);
        $secret = get_option('fdgc_mail_bridge_secret','') ?: ($settings['smartsheet_token'] ?? '');
        $signature = hash_hmac('sha256',"fdgc-mail-bridge-v1\n".$time."\nPOST\n".$path."\n".hash('sha256',$body),$secret);
        $reply = wp_remote_post('https://graycliff.onrender.com'.$path,['timeout'=>110,'redirection'=>0,'headers'=>['Content-Type'=>'application/json','X-FDGC-Time'=>$time,'X-FDGC-Signature'=>$signature],'body'=>$body]);
        if (is_wp_error($reply)) throw new RuntimeException('The service did not confirm the action. Refresh to check its state.');
        $result = json_decode(wp_remote_retrieve_body($reply),true);
        if (wp_remote_retrieve_response_code($reply)!==200 || !is_array($result)) throw new RuntimeException($result['error'] ?? 'Office attention is temporarily unavailable.');
        wp_send_json_success($result);
    } catch (Throwable $e) {
        wp_send_json_error(['message'=>$e->getMessage()],400);
    }
}

function fdgc_change_job_type_page() {
    $path = trim((string)parse_url($_SERVER['REQUEST_URI'] ?? '', PHP_URL_PATH), '/');
    if (!in_array($path, ['graycliff-office', 'graycliff-tech'], true)) return;
    ob_start(function ($html) {
        $editButton = <<<'HTML'
${role==='office'?'<button class="btn" data-act="edit_job">Edit job & schedule</button>':''}
HTML;
        if (strpos($html, $editButton) === false || strpos($html, 'function drawDetail(){') === false) return $html;
        $newButton = <<<'HTML'
${canAssign&&j.source!=='history'&&j.status!=='Field complete'&&!j.billingSubmitted?'<button class="btn" data-change-job-type>Change job type</button>':''}
HTML;
        $ui = <<<'JS'
const editableJobTypes = [['Standard','Regular'],['Outage','Emergency'],['CRQ','CRQ / nighttime maintenance'],['Project','Project']];
const receiptLabels = {NOT_RECORDED:'No acknowledgment recorded', WAITING_SOURCE:'Waiting for source', PAUSED:'Paused',
    NEEDS_REVIEW:'Needs review', REJECTED:'Rejected by Outlook', UNCERTAIN:'Send unconfirmed', DISPATCHING:'Send unconfirmed',
    ACCEPTED:'Accepted by Outlook', VERIFIED_SENT:'Verified in Sent Items'};
function attention(action, values={}) {return request('office_attention',{attentionAction:action,...values});}
async function updateReceipt(panel, job, action='status') {
    panel.querySelectorAll('button').forEach(button=>button.disabled=true);
    try {
        const result=await attention(action,{key:job.key});
        if (!panel.isConnected) return;
        panel.innerHTML=`<h3>Customer acknowledgment</h3><p><strong>${escape(receiptLabels[result.state]||result.state)}</strong> ${escape(result.detail||'')}</p><p>Jason’s intake alert: ${escape(result.alert||'No alert recorded')}</p><div class="actions"><button type="button" class="btn" data-ack-action="reconcile">Check Sent Items</button><button type="button" class="btn" data-ack-action="alert_reconcile">Verify Jason’s alert</button>${role==='office'&&result.canRetry&&job.source!=='history'?'<button type="button" class="btn" data-ack-action="retry">Retry acknowledgment</button>':''}</div><p data-attention-error role="alert"></p>`;
    } catch (error) {
        panel.querySelector('[data-attention-error]').textContent=error.message;
        panel.querySelectorAll('button').forEach(button=>button.disabled=false);
    }
}
function appendReceiptPanel() {
    if (!canAssign || view==='customer' || !detail?.job || !modal.open) return;
    const body=document.querySelector('#detailbody');
    if (body.querySelector('[data-receipt-panel],#jobtypeform,#reviewform,[data-billing-review-list]')) return;
    const panel=document.createElement('section');
    panel.className='panel copy';panel.dataset.receiptPanel='';
    panel.innerHTML='<h3>Customer acknowledgment</h3><p data-attention-error role="alert">Checking status…</p>';
    body.append(panel);
    const job=detail.job;
    panel.addEventListener('click',event=>{const button=event.target.closest('[data-ack-action]');if(button)updateReceipt(panel,job,button.dataset.ackAction);});
    updateReceipt(panel,job);
}
function addReviewAlert() {
    const form=document.querySelector('#reviewform');
    const key=form?.elements?.messageKey?.value;
    if (!canAssign || !key || form.querySelector('[data-review-alert]')) return;
    const button=document.createElement('button');
    button.type='button';button.className='btn';button.dataset.reviewAlert='';button.textContent='Verify Jason’s alert';
    const status=document.createElement('p');status.setAttribute('role','status');
    form.append(button,status);
    button.addEventListener('click',async()=>{
        button.disabled=true;
        try {const result=await attention('review_alert',{messageKey:key});status.textContent=result.alert||'No alert recorded.';}
        catch(error){status.textContent=error.message;}
        finally{button.disabled=false;}
    });
}
new MutationObserver(addReviewAlert).observe(document.querySelector('#detailbody'),{childList:true,subtree:true});
function billingCard(row) {
    return `<article class="record" data-billing-item="${escape(row.messageKey)}"><strong>${escape(row.subject)}</strong><p>${escape(row.kind)} · ${escape(row.state)}</p><p>${escape(row.detail||'')}</p>${(row.matches||[]).map(job=>`<button type="button" class="textbtn" data-billing-job="${escape(job.key)}">Open ${escape(job.title)}</button>`).join('')}<div class="actions"><button type="button" class="btn" data-billing-action="billing_inspect">Check matching job</button><button type="button" class="btn" data-billing-action="billing_recheck">Recheck and resolve</button></div><p data-billing-result role="status"></p></article>`;
}
async function showBillingReview() {
    if (view!=='office' || role!=='office') return;
    const body=document.querySelector('#detailbody');
    body.innerHTML='<div class="dialoghead"><h2>Billing Review</h2><button class="close" data-act="close" aria-label="Close">×</button></div><div class="dialogcontent" data-billing-review-list></div>';
    if (!modal.open) modal.showModal();
    const list=body.querySelector('[data-billing-review-list]');
    list.textContent='Loading billing exceptions…';
    try {
        const {rows}=await attention('billing_list');
        if (!list.isConnected) return;
        list.innerHTML=rows.length?rows.map(billingCard).join(''):'<p>No billing emails are waiting for review.</p>';
    } catch (error) {list.textContent=error.message;}
    list.addEventListener('click',async event=>{
        const job=event.target.closest('[data-billing-job]');
        if (job) {await open(job.dataset.billingJob);return;}
        const button=event.target.closest('[data-billing-action]');
        if (!button) return;
        const card=button.closest('[data-billing-item]');
        const status=card.querySelector('[data-billing-result]');
        card.querySelectorAll('button').forEach(control=>control.disabled=true);
        status.textContent='Checking the retained billing email…';
        try {
            const result=await attention(button.dataset.billingAction,{messageKey:card.dataset.billingItem});
            if (!card.isConnected) return;
            if (button.dataset.billingAction==='billing_inspect') card.outerHTML=billingCard(result);
            else if (result.state==='Completed') {toast(result.detail);card.remove();if(!list.querySelector('[data-billing-item]')) list.textContent='No billing emails are waiting for review.';}
            else status.textContent=result.detail;
        } catch(error) {status.textContent=error.message;}
        finally {card.querySelectorAll('button').forEach(control=>control.disabled=false);}
    });
}
document.addEventListener('click',event=>{if(event.target.closest('[data-office-billing-review]'))showBillingReview();});
function openIntakeReviewLink() {
    const key=new URLSearchParams(location.search).get('review');
    if (!key || !/^[a-f0-9]{64}$/.test(key) || !canAssign || view==='customer') return false;
    const queue=root.querySelector('[data-review-queue]');
    if (!queue) return false;
    queue.click();
    const item=Array.from(root.querySelectorAll('[data-review-item]')).find(button=>button.dataset.reviewItem===key);
    if (item) item.click();
    else toast('This assignment is no longer waiting in Manual Review.');
    return true;
}
async function showOnCall(form,job) {
    const panel=form.querySelector('[data-emergency-handoff]');
    const input=form.elements.onCall;
    input.checked=false;
    input.disabled=true;
    panel.hidden=form.elements.type.value!=='Outage';
    if (panel.hidden) return;
    const label=panel.querySelector('[data-on-call-name]');
    label.textContent='Checking on-call coverage…';
    try {
        const result=await request('job_on_call',{key:job.key});
        if (!form.isConnected || form.elements.type.value!=='Outage') return;
        if (!result.onCall) {label.textContent='No single enabled technician is on call for this area.';return;}
        input.value=result.onCall.id;
        input.disabled=false;
        label.textContent='Assign to '+result.onCall.name+' (on call) and notify their phone';
    } catch {
        label.textContent='On-call coverage could not be verified.';
    }
}
document.addEventListener('click', event => {
    if (!event.target.closest('[data-change-job-type]') || !canAssign || view==='customer' || !detail?.job) return;
    const j=detail.job;
    document.querySelector('#detailbody').innerHTML=`<div class="dialoghead"><h2>Change job type</h2><button class="close" data-act="close" aria-label="Close">×</button></div><form id="jobtypeform" class="dialogcontent"><p>${escape(j.title)}</p><label>Job type<select name="type">${editableJobTypes.map(([type,label])=>`<option value="${type}" ${type===j.type?'selected':''}>${label}</option>`).join('')}</select></label><div data-emergency-handoff hidden><label><input type="checkbox" name="onCall" disabled> <span data-on-call-name></span></label></div><div class="actions"><button type="submit" class="btn primary">Save job type</button><button type="button" class="btn" data-act="close">Cancel</button></div><p class="overdue" role="alert"></p></form>`;
    const form=document.querySelector('#jobtypeform');
    form.elements.type.addEventListener('change',()=>showOnCall(form,j));
    showOnCall(form,j);
});
document.addEventListener('submit', async event => {
    const form=event.target;
    if (form.id!=='jobtypeform') return;
    event.preventDefault();
    const button=form.querySelector('[type=submit]');
    if (button.disabled || !canAssign || view==='customer' || !detail?.job) return;
    button.disabled=true;
    const {key,updatedAt:version}=detail.job;
    try {
        const result=await request('change_job_type',{key,version,...Object.fromEntries(new FormData(form)),workspace:view});
        toast(result.message);
        await load();
        await open(key);
    } catch (error) {
        form.querySelector('[role=alert]').textContent=error.message;
        button.disabled=false;
    }
});
JS;
        $html = str_replace($editButton, $editButton.$newButton, $html);
        $html = str_replace('function drawDetail(){', $ui."\nfunction drawDetail(){queueMicrotask(appendReceiptPanel);", $html);
        $billingAnchor = 'data-customer-history="open">Graycliff activity history</button>';
        $html = str_replace($billingAnchor,$billingAnchor.'<button class="btn" data-office-billing-review>Billing Review</button>',$html);
        $html = str_replace("if(linkedJob&&view==='tech'&&jobs.some", "if(linkedJob&&(view==='tech'||view==='office')&&jobs.some", $html);
        return str_replace("load().then(()=>{if(linkedJob", "load().then(()=>{if(openIntakeReviewLink())return;if(linkedJob", $html);
    });
}

add_action('wp_ajax_fdgc_live', 'fdgc_change_job_type_ajax', 1);
add_action('wp_ajax_nopriv_fdgc_live', 'fdgc_change_job_type_ajax', 1);
add_action('wp_ajax_fdgc_live', 'fdgc_office_attention_ajax', 1);
add_action('wp_ajax_nopriv_fdgc_live', 'fdgc_office_attention_ajax', 1);
add_action('template_redirect', 'fdgc_change_job_type_page', -21);
