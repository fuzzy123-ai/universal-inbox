<?php
declare(strict_types=1);
ini_set('display_errors','0');
function require_valid(bool $ok): void {if(!$ok) throw new RuntimeException('photo_dates_unavailable');}
try {
    $user=stream_get_contents(STDIN,513);
    require_valid($user!==''&&strlen($user)<=512&&!str_contains($user,'/')&&!str_contains($user,'\\'));
    define('OC_CONSOLE',true);
    require_once '/var/www/html/lib/base.php';
    $owner=\OCP\Server::get(\OCP\IUserManager::class)->get($user);
    require_valid($owner!==null);
    \OCP\Server::get(\OCP\IUserSession::class)->setUser($owner);
    $home=\OCP\Server::get(\OCP\Files\IRootFolder::class)->getUserFolder($user);
    $db=\OCP\Server::get(\OCP\IDBConnection::class);
    $q=$db->getQueryBuilder();
    $root=$q->select('storage','path')->from('filecache')
      ->where($q->expr()->eq('fileid',$q->createNamedParameter($home->getId())))
      ->executeQuery()->fetchAssociative();
    require_valid(is_array($root));
    $q=$db->getQueryBuilder();
    $rows=$q->select('m.fileid','m.epoch','m.exif')->from('filecache','f')
      ->innerJoin('f','memories','m','m.fileid=f.fileid')
      ->where($q->expr()->eq('f.storage',$q->createNamedParameter($root['storage'])))
      ->andWhere($q->expr()->like('f.path',$q->createNamedParameter($db->escapeLikeParameter($root['path']).'/%')))
      ->executeQuery()->fetchAllAssociative();
    require_valid(count($rows)<=1000000);
    $manager=\OCP\Server::get(\OCP\FilesMetadata\IFilesMetadataManager::class);
    $result=['inspected'=>0,'dates_updated'=>0,'dates_verified'=>0,'without_capture_date'=>0];
    foreach($rows as $row) {
        ++$result['inspected'];
        $exif=json_decode($row['exif']??'{}',true,64);
        $source=null;
        foreach(['SubSecDateTimeOriginal','DateTimeOriginal','SubSecCreateDate','CreateDate',
                 'ContentCreateDate','CreationDate','MediaCreateDate'] as $field) {
            if(is_string($exif[$field]??null)&&preg_match('/^(?:18|19|20)[0-9]{2}[:-]/',$exif[$field])) {
                $source=$exif[$field];break;
            }
        }
        $epoch=(int)$row['epoch'];
        if($source===null||$epoch < -5364662400||$epoch>time()+86400) {++$result['without_capture_date'];continue;}
        $id=(int)$row['fileid'];
        $metadata=$manager->getMetadata($id,true);
        $key='photos-original_date_time';
        if(!$metadata->hasKey($key)||$metadata->getInt($key)!==$epoch) {
            $metadata->setInt($key,$epoch,true);
            $manager->saveMetadata($metadata);
            ++$result['dates_updated'];
        }
        $saved=$manager->getMetadata($id);
        require_valid($saved->hasKey($key)&&$saved->getInt($key)===$epoch);
        ++$result['dates_verified'];
    }
    echo json_encode($result,JSON_THROW_ON_ERROR);
} catch(Throwable $error) {echo '{"status":"photo_date_sync_unavailable"}';exit(1);}
