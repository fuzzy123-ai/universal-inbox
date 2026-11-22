<?php
declare(strict_types=1);
ini_set('display_errors','0');
$pd_phase='request';
try {
    require __DIR__.'/core.php';
    $request=json_decode(stream_get_contents(STDIN,8193),true,16,JSON_THROW_ON_ERROR);
    pd_check(is_array($request)&&in_array($request['action']??null,['scan','restore','import','list','preflight'],true));
    $pd_phase='bootstrap';$ctx=pd_init($request);$lock=pd_lock($ctx);
    if($request['action']==='scan') {$pd_phase='scan';$report=pd_scan($ctx);}
    elseif($request['action']==='restore') {$pd_phase='restore';$report=pd_restore($ctx,$request['token']);}
    elseif($request['action']==='import') {$pd_phase='import';$report=pd_import($ctx,$request['archive'],$request['destination']);}
    elseif($request['action']==='list') {
        $pd_phase='list';$pending=0;$heldBytes=0;
        foreach(glob($ctx['root'].'/quarantine/*/record.json') as $path) {$r=pd_read($path);if(in_array($r['state'],['prepared','quarantined'],true)) {++$pending;$heldBytes+=$r['source']['stat']['size'];}}
        $report=['status'=>'quarantine_status','pending'=>$pending,'held_bytes'=>$heldBytes,'retention_seconds'=>86400];
    } else {
        $pd_phase='preflight';$rows=pd_rows($ctx);$checked=0;
        foreach(array_slice($rows,0,1,true) as $row) {pd_protected($ctx,$ctx['home']->get($row['rel']));++$checked;}
        pd_check(class_exists(\OCA\Files_Trashbin\Events\MoveToTrashEvent::class));
        $report=['status'=>'preflight_passed','photos'=>count($rows),'protection_checked'=>$checked,'quarantine_outside_gallery'=>true,'retention_seconds'=>86400];
    }
    echo json_encode($report,JSON_THROW_ON_ERROR);
} catch(Throwable $error) {
    echo json_encode(['status'=>'photo_dedup_failed','phase'=>$pd_phase,'detail'=>$pd_detail??'none','kind'=>$error instanceof \OCP\Lock\LockedException?'locked':($error instanceof RuntimeException?'guard':($error instanceof Error?'php_error':'other'))],JSON_THROW_ON_ERROR);exit(1);
}
