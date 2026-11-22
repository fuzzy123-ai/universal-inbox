<?php
declare(strict_types=1);
// Native Nextcloud file operations; private state never appears in diagnostic output.
ini_set('display_errors','0');set_time_limit(0);
$pd_detail='none';
function pd_step(string $step): void {$GLOBALS['pd_detail']=$step;}
function pd_check(bool $ok): void {if(!$ok) throw new RuntimeException('photo_dedup_guard');}
function pd_save(string $path,array $data): void {
    $tmp=$path.'.'.bin2hex(random_bytes(8));$wire=json_encode($data,JSON_THROW_ON_ERROR);
    $fp=fopen($tmp,'xb');pd_check(is_resource($fp));
    try {pd_check(fwrite($fp,$wire)===strlen($wire)&&fflush($fp));if(function_exists('fsync')) pd_check(fsync($fp));} finally {if(is_resource($fp)) fclose($fp);}
    pd_check(chmod($tmp,0600)&&rename($tmp,$path));
}
function pd_read(string $path): array {
    pd_check(is_file($path)&&!is_link($path)&&filesize($path)<32000000);
    return json_decode(file_get_contents($path),true,48,JSON_THROW_ON_ERROR);
}
function pd_rel(string $path): bool {
    if($path===''||strlen($path)>2048||preg_match('/[\\\\\x00-\x1f]/',$path)) return false;
    foreach(explode('/',$path) as $part) if(in_array($part,['','.','..'],true)) return false;
    return true;
}
function pd_photo(string $path): bool {return preg_match('/\.(?:jpe?g|heic|heif|png|webp|gif|bmp|tiff?|dng|avif)$/i',$path)===1;}
final class PhotoDedupDeleteGuard {
    public static ?Closure $handler=null;
    public static function beforeDelete(array $params): void {if(self::$handler!==null) (self::$handler)($params);}
}
function pd_init(array $settings): array {
    $user=$settings['user'];$camera=$settings['camera'];
    pd_check(is_string($user)&&strlen($user)>0&&!preg_match('/[\/\\\\\x00-\x1f]/',$user)&&pd_rel($camera));
    if(!defined('OC_CONSOLE')) {define('OC_CONSOLE',true);require_once '/var/www/html/lib/base.php';}
    $owner=\OCP\Server::get(\OCP\IUserManager::class)->get($user);pd_check($owner!==null);
    \OCP\Server::get(\OCP\IUserSession::class)->setUser($owner);
    \OC_Util::setupFS($user);
    \OC_Hook::connect('OC_Filesystem','delete',PhotoDedupDeleteGuard::class,'beforeDelete');
    $home=\OCP\Server::get(\OCP\Files\IRootFolder::class)->getUserFolder($user);
    $base='/var/www/html/data/'.$user.'/files';pd_check(realpath($base)===$base&&!is_link($base));
    $root=dirname($base).'/.inbox-photo-dedup';
    if(!file_exists($root)) pd_check(mkdir($root,0700));
    pd_check(realpath($root)===$root&&!is_link($root)&&chmod($root,0700));
    foreach(['quarantine','archive-staging'] as $name) {
        $dir=$root.'/'.$name;if(!file_exists($dir)) pd_check(mkdir($dir,0700));pd_check(realpath($dir)===$dir&&!is_link($dir));
    }
    $db=\OCP\Server::get(\OCP\IDBConnection::class);
    return ['user'=>$user,'camera'=>$camera,'base'=>$base,'root'=>$root,'home'=>$home,'db'=>$db];
}
function pd_lock(array $ctx) {
    $fp=fopen($ctx['root'].'/worker.lock','c');pd_check(is_resource($fp)&&flock($fp,LOCK_EX|LOCK_NB));return $fp;
}
function pd_event(array $ctx,string $event,array $fields=[]): void {
    pd_check(in_array($event,['quarantined','purged','restored','review','archive_import','recovered'],true));
    $wire=json_encode(array_merge(['time'=>time(),'event'=>$event],$fields),JSON_THROW_ON_ERROR)."\n";
    $fp=fopen($ctx['root'].'/events.jsonl','ab');pd_check(is_resource($fp));
    try {pd_check(fwrite($fp,$wire)===strlen($wire)&&fflush($fp));if(function_exists('fsync')) pd_check(fsync($fp));} finally {if(is_resource($fp)) fclose($fp);}
    pd_check(chmod($ctx['root'].'/events.jsonl',0600));
}
function pd_stat(string $path): array {
    clearstatcache(true,$path);pd_check(is_file($path)&&!is_link($path)&&realpath($path)===$path);$s=stat($path);
    return ['ino'=>$s['ino'],'size'=>$s['size'],'mtime'=>$s['mtime'],'ctime'=>$s['ctime']];
}
function pd_hash(string $path): array {
    $a=pd_stat($path);$hash=hash_file('sha256',$path);pd_check(is_string($hash)&&pd_stat($path)===$a);return $a+['sha'=>$hash];
}
function pd_scope(array $ctx,string $rel): bool {return str_starts_with($rel,$ctx['camera'].'/')||str_starts_with($rel,'Photos/');}
function pd_rows(array $ctx): array {pd_step('rows');
    $db=$ctx['db'];$q=$db->getQueryBuilder();
    $home=$q->select('storage','path')->from('filecache')->where($q->expr()->eq('fileid',$q->createNamedParameter($ctx['home']->getId())))->executeQuery()->fetchAssociative();pd_check(is_array($home));
    $q=$db->getQueryBuilder();$rows=$q->select('fileid','path','etag','size')->from('filecache')
      ->where($q->expr()->eq('storage',$q->createNamedParameter($home['storage'])))
      ->andWhere($q->expr()->like('path',$q->createNamedParameter($db->escapeLikeParameter($home['path']).'/%')))->executeQuery()->fetchAllAssociative();
    pd_check(count($rows)<=100000);$out=[];
    foreach($rows as $row) {$rel=substr($row['path'],strlen($home['path'])+1);
        if(!pd_rel($rel)||!pd_scope($ctx,$rel)||!pd_photo($rel)) continue;
        $node=$ctx['home']->get($rel);
        if(!$node instanceof \OCP\Files\File||$node->getOwner()->getUID()!==$ctx['user']||$node->getStorage()->instanceOfStorage(\OCA\Files_External\Lib\Storage\Common::class)) continue;
        $path=$ctx['base'].'/'.$rel;if(!is_file($path)||is_link($path)||realpath($path)!==$path) continue;
        $out[(string)$row['fileid']]=['id'=>(int)$row['fileid'],'rel'=>$rel,'etag'=>(string)$row['etag'],'stat'=>pd_stat($path)];
    }return $out;
}
function pd_protected(array $ctx,$node): bool {pd_step('protect');
    $db=$ctx['db'];$ids=[];$p=$node;
    for($i=0;$i<30;$i++) {$ids[]=$p->getId();if($p->getId()===$ctx['home']->getId()) break;$p=$p->getParent();}
    pd_check(end($ids)===$ctx['home']->getId());
    foreach($ids as $id) {$q=$db->getQueryBuilder();$share=$q->select('id')->from('share')->where($q->expr()->eq('file_source',$q->createNamedParameter($id)))->setMaxResults(1)->executeQuery()->fetchOne();if($share!==false) return true;}
    $q=$db->getQueryBuilder();$album=$q->select('file_id')->from('photos_albums_files')->where($q->expr()->eq('file_id',$q->createNamedParameter($node->getId())))->setMaxResults(1)->executeQuery()->fetchOne();if($album!==false) return true;
    $tags=\OCP\Server::get(\OCP\ITagManager::class)->load('files')->getTagsForObjects([$node->getId()]);
    foreach($tags as $values) if(count($values)>0) return true;
    $system=\OCP\Server::get(\OCP\SystemTag\ISystemTagObjectMapper::class)->getTagIdsForObjects([(string)$node->getId()],'files');
    foreach($system as $values) if(count($values)>0) return true;
    return false;
}
function pd_resolve(array $ctx,int $id): ?array {
    foreach($ctx['home']->getById($id) as $node) {
        if(!$node instanceof \OCP\Files\File||$node->getOwner()->getUID()!==$ctx['user']) continue;
        $rel=$ctx['home']->getRelativePath($node->getPath());if(!is_string($rel)) continue;$rel=ltrim($rel,'/');
        if(!pd_rel($rel)||!pd_scope($ctx,$rel)) continue;
        $path=$ctx['base'].'/'.$rel;if(!is_file($path)||is_link($path)||realpath($path)!==$path) continue;
        return ['node'=>$node,'rel'=>$rel,'path'=>$path];
    }return null;
}
function pd_quarantine(array $ctx,array $copy,array $keeper): bool {
    $nodes=[];$locked=[];$sourceReleased=false;
    foreach([$copy,$keeper] as $f) {$r=pd_resolve($ctx,$f['id']);pd_check($r!==null&&$r['rel']===$f['rel']);$nodes[$f['id']]=$r['node'];}ksort($nodes,SORT_NUMERIC);
    try {
        pd_step('lock');foreach($nodes as $id=>$node) {
            $type=$id===$copy['id']?\OCP\Lock\ILockingProvider::LOCK_SHARED:\OCP\Lock\ILockingProvider::LOCK_EXCLUSIVE;
            $node->lock($type);$locked[]=['node'=>$node,'id'=>$id,'type'=>$type];
        }
        $file=$nodes[$copy['id']];$keep=$nodes[$keeper['id']];
        if(pd_protected($ctx,$file)) {
            $reviewPath=$ctx['root'].'/review.json';$reviews=is_file($reviewPath)?pd_read($reviewPath):[];
            $key=(string)$file->getId();$signature=$copy['sha'].':'.$keeper['id'];
            if(($reviews[$key]??null)!==$signature) {$reviews[$key]=$signature;pd_save($reviewPath,$reviews);pd_event($ctx,'review',['file_id'=>$file->getId(),'reason'=>'protected_reference']);}
            return false;
        }
        pd_step('hash');$a=pd_hash($ctx['base'].'/'.$copy['rel']);$b=pd_hash($ctx['base'].'/'.$keeper['rel']);
        pd_check($a['sha']===$b['sha']&&$a['sha']===$copy['sha']&&$a['size']===$b['size']);
        foreach(glob($ctx['root'].'/quarantine/*/record.json') as $priorPath) {
            $prior=pd_read($priorPath);
            if($prior['state']==='prepared'&&$prior['source']['id']===$copy['id']&&$prior['source']['sha']===$a['sha']) {
                $oldBackup=dirname($priorPath).'/original';pd_check(pd_hash($oldBackup)['sha']===$a['sha']);pd_check(unlink($oldBackup));
                $prior['state']='cancelled';pd_save($priorPath,$prior);
            }
        }
        pd_step('copy');$token=bin2hex(random_bytes(16));$qdir=$ctx['root'].'/quarantine/'.$token;pd_check(mkdir($qdir,0700));
        $backup=$qdir.'/original';$in=fopen($ctx['base'].'/'.$copy['rel'],'rb');$out=fopen($backup,'xb');pd_check(is_resource($in)&&is_resource($out));
        try {pd_check(stream_copy_to_stream($in,$out)===$a['size']&&fflush($out));if(function_exists('fsync')) pd_check(fsync($out));} finally {fclose($in);fclose($out);}
        pd_check(chmod($backup,0600)&&pd_hash($backup)['sha']===$a['sha']);
        $record=['token'=>$token,'state'=>'prepared','source'=>$copy,'keeper'=>$keeper,'created_at'=>time(),'purge_after'=>time()+86400];
        pd_save($qdir.'/record.json',$record);
        $dispatcher=\OCP\Server::get(\OCP\EventDispatcher\IEventDispatcher::class);$id=$file->getId();$user=$ctx['user'];
        $dispatcher->addListener(\OCA\Files_Trashbin\Events\MoveToTrashEvent::class,static function(\OCA\Files_Trashbin\Events\MoveToTrashEvent $event) use($id,$user):void {
            if($event->getNode()->getId()===$id&&$event->getNode()->getOwner()->getUID()===$user) $event->disableTrashBin();});
        // Hand off our shared source lock only after View::unlink holds its own shared
        // lock. Missing hook or a concurrent writer makes the native upgrade fail closed.
        $hookSeen=false;
        PhotoDedupDeleteGuard::$handler=static function(array $params) use($ctx,$copy,$keeper,$file,$backup,$a,&$sourceReleased,&$hookSeen):void {
            $absolute=\OC\Files\Filesystem::getView()->getAbsolutePath($params['path']??'');
            if($absolute!==$file->getPath()) return;
            pd_check(pd_hash($ctx['base'].'/'.$copy['rel'])['sha']===$a['sha']&&pd_hash($ctx['base'].'/'.$keeper['rel'])['sha']===$a['sha']&&pd_hash($backup)['sha']===$a['sha']);
            pd_check(!pd_protected($ctx,$file));
            $file->unlock(\OCP\Lock\ILockingProvider::LOCK_SHARED);$sourceReleased=true;$hookSeen=true;
        };
        pd_step('native_delete');pd_check(pd_hash($ctx['base'].'/'.$copy['rel'])['sha']===$a['sha']);$file->delete();pd_check($hookSeen&&$sourceReleased);PhotoDedupDeleteGuard::$handler=null;
        clearstatcache(true,$ctx['base'].'/'.$copy['rel']);pd_check(!file_exists($ctx['base'].'/'.$copy['rel'])&&!$ctx['home']->nodeExists($copy['rel']));
        $record['state']='quarantined';$record['created_at']=time();$record['purge_after']=$record['created_at']+86400;pd_save($qdir.'/record.json',$record);
        pd_event($ctx,'quarantined',['token'=>$token,'source'=>$copy['rel'],'keeper'=>$keeper['rel'],'purge_after'=>$record['purge_after']]);return true;
    } finally {
        PhotoDedupDeleteGuard::$handler=null;
        foreach(array_reverse($locked) as $item) {if($item['id']===$copy['id']&&$sourceReleased) continue;
            try {$item['node']->unlock($item['type']);}catch(Throwable $ignored){}
        }
    }
}
function pd_purge(array $ctx): array {pd_step('retention');
    $counts=['pending'=>0,'purged'=>0,'blocked'=>0,'prepared'=>0];$dirs=glob($ctx['root'].'/quarantine/*',GLOB_ONLYDIR);pd_check(count($dirs)<=50000);
    foreach($dirs as $dir) {
        pd_check(!is_link($dir)&&preg_match('/^[a-f0-9]{32}$/',basename($dir))===1);
        if(!is_file($dir.'/record.json')) {++$counts['blocked'];continue;}
        $r=pd_read($dir.'/record.json');pd_check($r['token']===basename($dir));
        if(in_array($r['state'],['purged','restored','cancelled'],true)) continue;
        if($r['state']==='prepared') {
            if(pd_resolve($ctx,$r['source']['id'])!==null) {++$counts['prepared'];continue;}
            pd_check(pd_hash($dir.'/original')['sha']===$r['source']['sha']);
            $r['state']='quarantined';$r['created_at']=time();$r['purge_after']=time()+86400;pd_save($dir.'/record.json',$r);pd_event($ctx,'recovered',['token'=>$r['token']]);
        }
        pd_check($r['state']==='quarantined'&&$r['purge_after']>=$r['created_at']+86400);
        if(time()<$r['purge_after']) {++$counts['pending'];continue;}
        $keeper=pd_resolve($ctx,$r['keeper']['id']);
        if($keeper===null) {++$counts['blocked'];continue;}
        $node=$keeper['node'];$node->lock(\OCP\Lock\ILockingProvider::LOCK_EXCLUSIVE);
        try {
            if(pd_hash($keeper['path'])['sha']!==$r['source']['sha']) {++$counts['blocked'];continue;}
            pd_check(pd_hash($dir.'/original')['sha']===$r['source']['sha']);
            $r['state']='purged';$r['purged_at']=time();
            // Mark intention first; an interrupted purge never deletes an unverified original.
            pd_check(unlink($dir.'/original'));pd_save($dir.'/record.json',$r);pd_event($ctx,'purged',['token'=>$r['token']]);++$counts['purged'];
        } finally {$node->unlock(\OCP\Lock\ILockingProvider::LOCK_EXCLUSIVE);}
    }return $counts;
}
function pd_scan(array $ctx): array {pd_step('scan');
    $rows=pd_rows($ctx);$indexPath=$ctx['root'].'/index.json';$old=is_file($indexPath)?pd_read($indexPath):[];$index=[];$groups=[];$hashed=0;$cached=0;$unstable=0;
    $restores=is_file($ctx['root'].'/restores.json')?pd_read($ctx['root'].'/restores.json'):[];
    foreach($rows as $id=>$f) {
        $prior=$old[$id]??null;$same=$prior!==null&&$prior['stat']===$f['stat']&&$prior['etag']===$f['etag'];
        $f['first_seen']=$same?$prior['first_seen']:time();
        if($same) {$f['sha']=$prior['sha'];++$cached;} else {$f['sha']=pd_hash($ctx['base'].'/'.$f['rel'])['sha'];++$hashed;}
        $f['restored']=isset($restores[$id])&&$restores[$id]===$f['sha'];$index[$id]=$f;
        if(time()-$f['first_seen']<60||time()-$f['stat']['ctime']<60) {++$unstable;continue;}
        $groups[$f['sha']][]=$f;
    }
    pd_save($indexPath,$index);$duplicates=0;$quarantined=0;$review=0;
    foreach($groups as $matches) {
        if(count($matches)<2) continue;
        usort($matches,static function(array $a,array $b) use($ctx):int {
            $rank=static fn(array $f):int=>str_starts_with($f['rel'],$ctx['camera'].'/')?0:1;
            return ($rank($a)<=>$rank($b))?:($a['id']<=>$b['id']);});
        $keeper=$matches[0];
        foreach(array_slice($matches,1) as $copy) {++$duplicates;
            if($copy['restored']) {++$review;continue;}
            if(pd_quarantine($ctx,$copy,$keeper)) {++$quarantined;unset($index[(string)$copy['id']]);} else ++$review;
        }
    }
    pd_save($indexPath,$index);$purge=pd_purge($ctx);
    return ['status'=>'passed','photos'=>count($index),'hashed'=>$hashed,'cached'=>$cached,'unstable'=>$unstable,'duplicate_candidates'=>$duplicates,
        'quarantined'=>$quarantined,'review'=>$review,'pending'=>$purge['pending'],'purged'=>$purge['purged'],'blocked'=>$purge['blocked'],'prepared'=>$purge['prepared']];
}
function pd_restore(array $ctx,string $token): array {
    pd_check(preg_match('/^[a-f0-9]{32}$/',$token)===1);$dir=$ctx['root'].'/quarantine/'.$token;$r=pd_read($dir.'/record.json');
    pd_check(in_array($r['state'],['prepared','quarantined'],true)&&$r['token']===$token&&pd_hash($dir.'/original')['sha']===$r['source']['sha']);
    $rel=$r['source']['rel'];pd_check(pd_rel($rel)&&pd_scope($ctx,$rel));$parent=dirname($rel);pd_check($ctx['home']->nodeExists($parent));$folder=$ctx['home']->get($parent);
    $name=basename($rel);if($folder->nodeExists($name)) $name=pathinfo($name,PATHINFO_FILENAME).'-wiederhergestellt-'.substr($token,0,8).'.'.pathinfo($name,PATHINFO_EXTENSION);
    pd_check(!$folder->nodeExists($name));$stream=fopen($dir.'/original','rb');pd_check(is_resource($stream));
    try {$node=$folder->newFile($name,$stream);} finally {if(is_resource($stream)) fclose($stream);}
    $newRel=$parent.'/'.$name;pd_check(pd_hash($ctx['base'].'/'.$newRel)['sha']===$r['source']['sha']);$node->touch($r['source']['stat']['mtime']);
    $restores=is_file($ctx['root'].'/restores.json')?pd_read($ctx['root'].'/restores.json'):[];$restores[(string)$node->getId()]=$r['source']['sha'];pd_save($ctx['root'].'/restores.json',$restores);
    $r['state']='restored';$r['restored_file_id']=$node->getId();$r['restored_at']=time();pd_save($dir.'/record.json',$r);pd_event($ctx,'restored',['token'=>$token,'file_id'=>$node->getId()]);
    pd_check(unlink($dir.'/original'));return ['status'=>'restored','restored'=>1];
}
function pd_import(array $ctx,string $archive,string $destination): array {
    pd_check(pd_rel($archive)&&str_ends_with(strtolower($archive),'.zip')&&pd_rel($destination)&&str_starts_with($destination,'Photos/'));
    $archivePath=$ctx['base'].'/'.$archive;$identity=pd_stat($archivePath);pd_check($identity['size']<=16000000000);
    $rows=pd_rows($ctx);$known=[];$cached=is_file($ctx['root'].'/index.json')?pd_read($ctx['root'].'/index.json'):[];
    foreach($rows as $id=>$f) {
        $prior=$cached[$id]??null;
        $f['sha']=$prior!==null&&$prior['stat']===$f['stat']&&$prior['etag']===$f['etag']?$prior['sha']:pd_hash($ctx['base'].'/'.$f['rel'])['sha'];
        $known[$f['sha']][]=$f;
    }
    $zip=new ZipArchive();pd_check($zip->open($archivePath,ZipArchive::RDONLY)===true&&$zip->numFiles<=20000);
    $total=0;$names=[];
    for($i=0;$i<$zip->numFiles;$i++) {$s=$zip->statIndex($i);$name=$s['name'];pd_check(pd_rel(rtrim($name,'/'))&&!str_contains($name,'\\'));
        $opsys=0;$attrs=0;if($zip->getExternalAttributesIndex($i,$opsys,$attrs)&&$opsys===3) pd_check((($attrs>>16)&0170000)!==0120000);
        pd_check(($s['encryption_method']??0)===0&&!isset($names[$name]));$names[$name]=true;$total+=$s['size'];pd_check($total<=32000000000);
        pd_check(str_ends_with($name,'/')||pd_photo($name));}
    pd_check(disk_free_space($ctx['root'])>min($total,1073741824)+1073741824);
    $counts=['status'=>'archive_imported','imported'=>0,'skipped'=>0];
    for($i=0;$i<$zip->numFiles;$i++) {
        $s=$zip->statIndex($i);$name=$s['name'];if(str_ends_with($name,'/')) continue;
        $temp=$ctx['root'].'/archive-staging/'.bin2hex(random_bytes(16));$in=$zip->getStream($name);$out=fopen($temp,'xb');pd_check(is_resource($in)&&is_resource($out));
        try {pd_check(stream_copy_to_stream($in,$out)===$s['size']&&fflush($out));} finally {fclose($in);fclose($out);}
        try {
            pd_check(hash_file('crc32b',$temp)===sprintf('%08x',$s['crc']&0xffffffff));$hash=pd_hash($temp)['sha'];$exists=false;
            foreach($known[$hash]??[] as $f) {$existing=pd_resolve($ctx,$f['id']);if($existing!==null&&pd_hash($existing['path'])['sha']===$hash) {$exists=true;break;}}
            if($exists) {++$counts['skipped'];continue;}
            $target=$destination.'/'.$name;$parts=explode('/',dirname($target));$folder=$ctx['home'];
            foreach($parts as $part) {$folder=$folder->nodeExists($part)?$folder->get($part):$folder->newFolder($part);pd_check($folder instanceof \OCP\Files\Folder&&$folder->getOwner()->getUID()===$ctx['user']);}
            $filename=basename($target);pd_check(!$folder->nodeExists($filename));$stream=fopen($temp,'rb');
            try {$file=$folder->newFile($filename,$stream);} finally {if(is_resource($stream)) fclose($stream);}
            pd_check(pd_hash($ctx['base'].'/'.$target)['sha']===$hash);$file->touch((int)$s['mtime']);
            $known[$hash][]=['id'=>$file->getId(),'rel'=>$target];++$counts['imported'];
        } finally {if(is_file($temp)) pd_check(unlink($temp));}
    }
    $zip->close();pd_check(pd_stat($archivePath)===$identity);pd_event($ctx,'archive_import',['imported'=>$counts['imported'],'skipped'=>$counts['skipped']]);return $counts;
}
