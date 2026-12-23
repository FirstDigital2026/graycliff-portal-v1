<?php
/** Graycliff job category editing for office accounts and dispatch leads. */
if (!defined('ABSPATH')) exit;

function fdgc_change_job_type_ajax() {
    if (($_POST['op'] ?? '') !== 'change_job_type') return;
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
    $lock = null;
    $error = '';
    $result = '';
    try {
        if (!isset($labels[$type]) || !preg_match('/^(florence|columbia):[0-9]+$/D', $key)) {
            throw new RuntimeException('Choose a job type on the active board.');
        }
        $lock = $portal::lock();
        [$sheet, $row, $job] = $portal::context($key);
        if ($job['source'] === 'history' || in_array($job['status'], ['Field complete', 'Billed', 'Canceled'], true) || !empty($job['billingSubmitted'])) {
            throw new RuntimeException('Finished and canceled jobs are read-only.');
        }
        if ($job['type'] === $type) {
            $result = 'Job type is already '.$labels[$type].'.';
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
            if ($type === 'Project') $values['Portal Project Setup Review'] = 'Project setup is pending.';
            $sheet = $portal::ensure_columns($sheet, array_keys($values));
            $portal::update_row($sheet, $row, $values);
            $result = 'Job type changed to '.$labels[$type].'.';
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
document.addEventListener('click', event => {
    if (!event.target.closest('[data-change-job-type]') || !canAssign || view==='customer' || !detail?.job) return;
    const j=detail.job;
    document.querySelector('#detailbody').innerHTML=`<div class="dialoghead"><h2>Change job type</h2><button class="close" data-act="close" aria-label="Close">×</button></div><form id="jobtypeform" class="dialogcontent"><p>${escape(j.title)}</p><label>Job type<select name="type">${editableJobTypes.map(([type,label])=>`<option value="${type}" ${type===j.type?'selected':''}>${label}</option>`).join('')}</select></label><div class="actions"><button type="submit" class="btn primary">Save job type</button><button type="button" class="btn" data-act="close">Cancel</button></div><p class="overdue" role="alert"></p></form>`;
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
        const result=await request('change_job_type',{key,version,type:new FormData(form).get('type'),workspace:view});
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
        return str_replace('function drawDetail(){', $ui."\nfunction drawDetail(){", $html);
    });
}

add_action('wp_ajax_fdgc_live', 'fdgc_change_job_type_ajax', 1);
add_action('wp_ajax_nopriv_fdgc_live', 'fdgc_change_job_type_ajax', 1);
add_action('template_redirect', 'fdgc_change_job_type_page', -21);
