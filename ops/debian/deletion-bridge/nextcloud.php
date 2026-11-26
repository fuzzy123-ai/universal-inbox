<?php
declare(strict_types=1);

use OC\Files\Filesystem;
use OC\Files\Storage\Home;
use OC\Files\Storage\Wrapper\Wrapper;
use OC\Lock\NoopLockingProvider;
use OCA\Files_Sharing\SharedStorage;
use OCA\Files_Trashbin\Events\MoveToTrashEvent;
use OCA\Files_Trashbin\Trash\ITrashManager;
use OCP\App\IAppManager;
use OCP\Constants;
use OCP\Encryption\IManager as EncryptionManager;
use OCP\EventDispatcher\IEventDispatcher;
use OCP\Files\File;
use OCP\Files\Folder;
use OCP\Files\IRootFolder;
use OCP\Files\Node;
use OCP\IConfig;
use OCP\IDBConnection;
use OCP\IUser;
use OCP\IUserManager;
use OCP\IUserSession;
use OCP\Lock\ILockingProvider;
use OCP\Lock\LockedException;
use OCP\Server;

const INBOX_NC_VERSION = '33.0.5.1';
const INBOX_NC_FOLDER = 'Universal Inbox';
const INBOX_MAX_ENTRIES = 20000;

final class InboxGuard extends RuntimeException
{
}

final class InboxDeleteHooks
{
    public static ?Closure $before = null;

    public static function before(array $params): void
    {
        if (self::$before !== null) {
            (self::$before)($params);
        }
    }
}

function guard(bool $condition): void
{
    if (!$condition) {
        throw new InboxGuard('inbox_guard');
    }
}

function requireFields(mixed $value, array $fields): void
{
    guard(is_array($value) && count($value) === count($fields)
        && array_diff_key($value, array_fill_keys($fields, true)) === []);
}

function sameRecord(array $left, array $right): bool
{
    ksort($left);
    ksort($right);
    return $left === $right;
}

function validUid(mixed $uid): bool
{
    return is_string($uid) && $uid !== '.' && $uid !== '..'
        && preg_match('/\A[A-Za-z0-9_.@-]{1,128}\z/D', $uid) === 1;
}

function positiveId(mixed $value): bool
{
    return is_string($value) && preg_match('/\A[1-9][0-9]{0,17}\z/D', $value) === 1;
}

function validRelative(mixed $path): bool
{
    return is_string($path) && $path !== '' && strlen($path) <= 2048
        && preg_match('~[\\\\\x00-\x1f\x7f]~', $path) === 0
        && array_intersect(explode('/', $path), ['', '.', '..']) === [];
}

function useUser(string $uid): IUser
{
    $user = Server::get(IUserManager::class)->get($uid);
    guard($user instanceof IUser && $user->getUID() === $uid && $user->isEnabled());
    OC_Util::tearDownFS();
    Server::get(IUserSession::class)->setUser($user);
    OC_Util::setupFS($uid);
    guard(Filesystem::getView()?->getRoot() === "/$uid/files");
    return $user;
}

function canonicalHome(IUser $user): string
{
    $home = rtrim($user->getHome(), '/');
    guard($home !== '' && realpath($home) === $home && is_dir($home)
        && is_readable($home) && is_executable($home));
    return $home;
}

function isNativeHome(Node $node, string $owner): bool
{
    $storage = $node->getStorage();
    return $storage->instanceOfStorage(Home::class)
        && $storage->getId() === 'home::' . $owner
        && $node->getOwner()?->getUID() === $owner;
}

function nativeShareApplies(string $folderId, string $service, string $owner): bool
{
    $row = firstRow('share', ['id', 'expiration', 'accepted', 'share_with', 'uid_owner'], ['file_source' => (int)$folderId,
        'share_type' => 0, 'share_with' => $service, 'uid_owner' => $owner,
        'permissions' => Constants::PERMISSION_READ | Constants::PERMISSION_CREATE,
        'item_type' => 'folder']);
    return is_array($row) && $row['share_with'] === $service && $row['uid_owner'] === $owner
        && (is_int($row['accepted']) || (is_string($row['accepted']) && ctype_digit($row['accepted'])))
        && (int)$row['accepted'] === \OCP\Share\IShare::STATUS_ACCEPTED
        && ($row['expiration'] === null
        || (is_string($row['expiration']) && strtotime($row['expiration']) > time()));
}

function scopeContext(string $serviceUid): array
{
    $GLOBALS['inboxPhase'] = 'scope_user';
    $service = useUser($serviceUid);
    $root = Server::get(IRootFolder::class);
    $serviceFolder = $root->getUserFolder($serviceUid)->get(INBOX_NC_FOLDER);
    guard($serviceFolder instanceof Folder);
    $GLOBALS['inboxPhase'] = 'scope_shared';
    $storage = $serviceFolder->getStorage();
    $shared = $storage instanceof SharedStorage ? $storage : null;
    if ($shared === null && $storage instanceof Wrapper) {
        $shared = $storage->getInstanceOfStorage(SharedStorage::class);
    }
    guard($shared instanceof SharedStorage && $serviceFolder->getInternalPath() === '');
    $GLOBALS['inboxPhase'] = 'scope_share';
    $share = $shared->getShare();
    $ownerUid = $share->getShareOwner();
    $folderId = (string)$serviceFolder->getId();
    $GLOBALS['inboxPhase'] = 'scope_service_home';
    $serviceHome = canonicalHome($service);
    $GLOBALS['inboxPhase'] = 'scope_share_permissions';
    $GLOBALS['inboxChecks'] = ['owner_valid' => validUid($ownerUid), 'owner_distinct' => $ownerUid !== $serviceUid, 'folder_id_valid' => positiveId($folderId), 'share_user' => $share->getShareType() === 0, 'share_folder' => $share->getNodeType() === 'folder', 'share_recipient' => nativeShareApplies($folderId, $serviceUid, $ownerUid), 'read_create_only' => $share->getPermissions() === (Constants::PERMISSION_READ | Constants::PERMISSION_CREATE)];
    guard(validUid($ownerUid) && $ownerUid !== $serviceUid && positiveId($folderId)
        && $share->getShareType() === 0
        && $share->getNodeType() === 'folder'
        && nativeShareApplies($folderId, $serviceUid, $ownerUid)
        && $share->getPermissions() === (Constants::PERMISSION_READ | Constants::PERMISSION_CREATE));

    $GLOBALS['inboxPhase'] = 'scope_owner';
    $owner = useUser($ownerUid);
    $folderNodes = array_values($root->getUserFolder($ownerUid)->getById((int)$folderId));
    guard(count($folderNodes) === 1 && $folderNodes[0] instanceof Folder);
    $folder = $folderNodes[0];
    $GLOBALS['inboxPhase'] = 'scope_home';
    guard(isNativeHome($folder, $ownerUid));
    $storageId = (string)$folder->getStorage()->getCache()->getNumericStorageId();
    $instance = Server::get(IConfig::class)->getSystemValueString('instanceid');
    $internal = $folder->getInternalPath();
    guard(positiveId($storageId) && preg_match('/\A[A-Za-z0-9]{6,64}\z/D', $instance) === 1
        && validRelative($internal) && str_starts_with($internal, 'files/'));
    $ownerHome = canonicalHome($owner);
    guard(realpath($ownerHome . '/' . $internal) === $ownerHome . '/' . $internal);
    $GLOBALS['inboxPhase'] = 'scope_trash';
    guard(Server::get(IAppManager::class)->isEnabledForUser('files_trashbin', $owner));
    guard(!Server::get(EncryptionManager::class)->isEnabled());
    guard(!$folder->isEncrypted());

    $scope = [
        'version' => INBOX_NC_VERSION,
        'owner' => $ownerUid,
        'folder_id' => $folderId,
        'storage_id' => $storageId,
        'service_uid' => $serviceUid,
        'instance' => $instance,
    ];
    return compact('scope', 'owner', 'service', 'root', 'folder', 'ownerHome', 'serviceHome', 'internal');
}

function firstRow(string $table, array $columns, array $conditions): array|false
{
    $query = Server::get(IDBConnection::class)->getQueryBuilder();
    $query->select(...$columns)->from($table)->setMaxResults(1);
    foreach ($conditions as $column => $value) {
        $query->andWhere($query->expr()->eq($column, $query->createNamedParameter($value)));
    }
    $result = $query->executeQuery();
    try {
        return $result->fetchAssociative();
    } finally {
        $result->closeCursor();
    }
}

function pathExistsInDirectory(string $directory, Closure $matches): bool
{
    clearstatcache(true, $directory);
    if (!file_exists($directory) && !is_link($directory)) {
        return false;
    }
    guard(realpath($directory) === $directory && is_dir($directory)
        && is_readable($directory) && is_executable($directory));
    $count = 0;
    foreach (new DirectoryIterator($directory) as $entry) {
        guard(++$count <= INBOX_MAX_ENTRIES);
        if (!$entry->isDot() && $matches($entry->getFilename())) {
            return true;
        }
    }
    return false;
}

function hasRecoverableCopy(array $ctx, string $name, string $relative, string $fileId): bool
{
    // A former recipient can retain its own trash after the owner restores.
    // Do not delete that user's data; deny this operation instead.
    if (firstRow('files_trash', ['id'], ['id' => $name]) !== false) {
        return true;
    }
    $trash = Server::get(ITrashManager::class);
    foreach (['owner', 'service'] as $role) {
        $user = $ctx[$role];
        $home = $ctx[$role . 'Home'];
        if ($trash->getTrashNodeById($user, (int)$fileId) !== null
            || firstRow('files_trash', ['id'], ['user' => $user->getUID(), 'id' => $name]) !== false
            || pathExistsInDirectory($home . '/files_trashbin/files',
                static fn (string $entry): bool => str_starts_with($entry, $name . '.d'))
            || pathExistsInDirectory($home . '/files_trashbin/versions',
                static fn (string $entry): bool => str_starts_with($entry, $name . '.v')
                    || str_starts_with($entry, $name . '.d'))) {
            return true;
        }
    }
    return pathExistsInDirectory($ctx['ownerHome'] . '/files_versions/' . dirname($relative),
        static fn (string $entry): bool => $entry === $name || str_starts_with($entry, $name . '.v'));
}

function ordinaryStat(array $stat): bool
{
    return ($stat['mode'] & 0170000) === 0100000 && $stat['nlink'] === 1;
}

function statIdentity(array $stat): array
{
    return [
        'dev' => (string)$stat['dev'],
        'ino' => (string)$stat['ino'],
        'ctime' => (string)$stat['ctime'],
        'mtime' => (string)$stat['mtime'],
    ];
}

function verifiedStat(string $path, array $item): array
{
    clearstatcache(true, $path);
    $before = @lstat($path);
    guard(is_array($before) && ordinaryStat($before) && realpath($path) === $path
        && $before['size'] === $item['size_bytes']);
    $handle = @fopen($path, 'rb');
    guard(is_resource($handle));
    try {
        $opened = fstat($handle);
        guard(is_array($opened) && ordinaryStat($opened)
            && statIdentity($opened) === statIdentity($before));
        $digest = hash_init('sha256');
        $count = hash_update_stream($digest, $handle, $item['size_bytes'] + 1);
        guard($count === $item['size_bytes'] && hash_equals($item['sha256'], hash_final($digest)));
    } finally {
        fclose($handle);
    }
    clearstatcache(true, $path);
    $after = @lstat($path);
    guard(is_array($after) && ordinaryStat($after) && $after['size'] === $item['size_bytes']
        && statIdentity($after) === statIdentity($before));
    return statIdentity($after);
}

function resolveFile(array $ctx, string $name): File
{
    $folder = $ctx['root']->get($ctx['folder']->getPath());
    guard($folder instanceof Folder && isNativeHome($folder, $ctx['scope']['owner'])
        && (string)$folder->getId() === $ctx['scope']['folder_id']);
    $file = $folder->get($name);
    guard($file instanceof File && $file->getPath() === $folder->getPath() . '/' . $name
        && $file->getInternalPath() === $ctx['internal'] . '/' . $name
        && isNativeHome($file, $ctx['scope']['owner']) && !$file->isEncrypted()
        && (string)$file->getStorage()->getCache()->getNumericStorageId() === $ctx['scope']['storage_id']);
    return $file;
}

function capture(array $ctx, array $item, string $name): array
{
    $file = resolveFile($ctx, $name);
    $fileId = (string)$file->getId();
    $internal = $file->getInternalPath();
    $relative = substr($internal, strlen('files/'));
    $row = firstRow('filecache', ['storage', 'parent', 'path', 'etag', 'size'], ['fileid' => (int)$fileId]);
    guard(positiveId($fileId) && is_array($row) && (string)$row['storage'] === $ctx['scope']['storage_id']
        && (string)$row['parent'] === $ctx['scope']['folder_id'] && $row['path'] === $internal
        && (int)$row['size'] === $item['size_bytes'] && $row['etag'] === $file->getEtag()
        && preg_match('/\A[\x21\x23-\x7e]{1,160}\z/D', $row['etag']) === 1);
    guard(firstRow('share', ['id'], ['file_source' => (int)$fileId]) === false);
    guard(!hasRecoverableCopy($ctx, $name, $relative, $fileId));
    return ['file_id' => $fileId, 'etag' => '"' . $row['etag'] . '"', 'relative' => $relative]
        + verifiedStat($ctx['ownerHome'] . '/' . $internal, $item);
}

function permanentlyAbsent(array $ctx, string $name, array $snapshot): bool
{
    $fileId = $snapshot['file_id'];
    if (firstRow('filecache', ['fileid'], ['fileid' => (int)$fileId]) !== false
        || hasRecoverableCopy($ctx, $name, $snapshot['relative'], $fileId)) {
        return false;
    }
    foreach (array_unique([$snapshot['relative'], substr($ctx['internal'], 6) . '/' . $name]) as $relative) {
        $path = $ctx['ownerHome'] . '/files/' . $relative;
        clearstatcache(true, $path);
        $current = @lstat($path);
        if (is_array($current) && (string)$current['dev'] === $snapshot['dev']
            && (string)$current['ino'] === $snapshot['ino']) {
            return false;
        }
    }
    return true;
}

function runPhp(array $request): array
{
    $op = $request['op'] ?? null;
    guard(in_array($op, ['scope', 'bind', 'check', 'purge', 'absent'], true));
    $fields = match ($op) {
        'scope' => ['op', 'service_uid'],
        'bind' => ['op', 'scope', 'item', 'target_name'],
        default => ['op', 'scope', 'item', 'target_name', 'snapshot'],
    };
    requireFields($request, $fields);
    if ($op !== 'scope') {
        requireFields($request['scope'], ['version', 'owner', 'folder_id', 'storage_id', 'service_uid', 'instance']);
    }
    $serviceUid = $op === 'scope' ? $request['service_uid'] : $request['scope']['service_uid'];
    guard(validUid($serviceUid));

    define('OC_CONSOLE', true);
    require '/var/www/html/lib/base.php';
    require '/var/www/html/version.php';
    guard($OC_Version === [33, 0, 5, 1]);
    guard(!(Server::get(ILockingProvider::class) instanceof NoopLockingProvider));
    $ctx = scopeContext($serviceUid);
    if ($op === 'scope') {
        return ['ok' => true, 'scope' => $ctx['scope']];
    }
    guard(sameRecord($request['scope'], $ctx['scope']));
    $item = $request['item'];
    $name = $request['target_name'];
    requireFields($item, ['id', 'filename', 'sha256', 'size_bytes']);
    guard(is_string($item['id']) && preg_match('/\A[0-9a-f]{32}\z/D', $item['id']) === 1
        && is_string($item['filename']) && strlen($item['filename']) <= 4096
        && is_string($item['sha256']) && preg_match('/\A[0-9a-f]{64}\z/D', $item['sha256']) === 1
        && is_int($item['size_bytes']) && $item['size_bytes'] >= 0
        && $item['size_bytes'] <= 2147483648);
    guard(validRelative($name) && !str_contains($name, '/') && strlen($name) <= 180
        && preg_match('~\A.+ \[' . $item['id'] . '\](?:\.[A-Za-z0-9]{1,16})?\z~uD', $name) === 1
        && strtolower(pathinfo($name, PATHINFO_EXTENSION)) !== 'part');

    $snapshot = $request['snapshot'] ?? null;
    if ($op !== 'bind') {
        requireFields($snapshot, ['file_id', 'etag', 'relative', 'dev', 'ino', 'ctime', 'mtime']);
        guard(positiveId($snapshot['file_id']) && validRelative($snapshot['relative'])
            && basename($snapshot['relative']) === $name
            && is_string($snapshot['etag']) && strlen($snapshot['etag']) <= 162);
        foreach (['dev', 'ino', 'ctime', 'mtime'] as $field) {
            guard(is_string($snapshot[$field]) && preg_match('/\A[0-9]{1,20}\z/D', $snapshot[$field]) === 1);
        }
    }
    if ($op === 'absent') {
        return ['ok' => true, 'matches' => permanentlyAbsent($ctx, $name, $snapshot)];
    }

    $file = resolveFile($ctx, $name);
    $file->lock(ILockingProvider::LOCK_SHARED);
    $handedOff = false;
    try {
        $now = capture($ctx, $item, $name);
        if ($op === 'bind') {
            return ['ok' => true, 'snapshot' => $now];
        }
        $matches = sameRecord($snapshot, $now);
        if ($op === 'check') {
            return ['ok' => true, 'matches' => $matches];
        }
        guard($matches && $file->isDeletable());
        $target = $file->getPath();
        $suppressed = false;
        guard(OC_Hook::connect(Filesystem::CLASSNAME, Filesystem::signal_delete, InboxDeleteHooks::class, 'before'));
        InboxDeleteHooks::$before = static function (array $params) use (
            $ctx, $item, $name, $snapshot, $file, $target, &$handedOff
        ): void {
            $previous = $params[Filesystem::signal_param_run] ?? false;
            $params[Filesystem::signal_param_run] = false;
            $relative = $params[Filesystem::signal_param_path] ?? null;
            guard($previous === true && is_string($relative) && !$handedOff
                && Filesystem::getView()?->getAbsolutePath($relative) === $target
                && sameRecord($snapshot, capture($ctx, $item, $name)));
            $file->unlock(ILockingProvider::LOCK_SHARED);
            $handedOff = true;
            $params[Filesystem::signal_param_run] = true;
        };
        Server::get(IEventDispatcher::class)->addListener(
            MoveToTrashEvent::class,
            static function (MoveToTrashEvent $event) use ($ctx, $target, $snapshot, &$handedOff, &$suppressed): void {
                $node = $event->getNode();
                guard($handedOff && !$suppressed && $node instanceof File && $node->getPath() === $target
                    && (string)$node->getId() === $snapshot['file_id']
                    && isNativeHome($node, $ctx['scope']['owner'])
                    && firstRow('share', ['id'], ['file_source' => (int)$snapshot['file_id']]) === false
                    && nativeShareApplies($ctx['scope']['folder_id'], $ctx['scope']['service_uid'], $ctx['scope']['owner']));
                $event->disableTrashBin();
                $suppressed = true;
            }
        );
        $file->delete();
        guard($handedOff && $suppressed && permanentlyAbsent($ctx, $name, $snapshot));
        return ['ok' => true, 'purged' => true];
    } finally {
        InboxDeleteHooks::$before = null;
        if (!$handedOff) {
            $file->unlock(ILockingProvider::LOCK_SHARED);
        }
    }
}

ini_set('display_errors', '0');
ini_set('log_errors', '0');
$bufferLevel = ob_get_level();
ob_start();
try {
    $line = fgets(STDIN, 65537);
    guard(is_string($line) && str_ends_with($line, "\n") && fgetc(STDIN) === false);
    $input = json_decode($line, true, 12, JSON_THROW_ON_ERROR);
    guard(is_array($input));
    $result = runPhp($input);
} catch (LockedException) {
    $result = ['ok' => false, 'code' => 'locked'];
} catch (InboxGuard | JsonException) {
    $result = ['ok' => false, 'code' => 'guard', 'phase' => $GLOBALS['inboxPhase'] ?? 'bootstrap', 'checks' => $GLOBALS['inboxChecks'] ?? []];
} catch (Throwable) {
    $result = ['ok' => false, 'code' => 'unavailable', 'phase' => $GLOBALS['inboxPhase'] ?? 'bootstrap', 'checks' => $GLOBALS['inboxChecks'] ?? []];
} finally {
    while (ob_get_level() > $bufferLevel) {
        ob_end_clean();
    }
}
echo json_encode($result, JSON_THROW_ON_ERROR) . "\n";
