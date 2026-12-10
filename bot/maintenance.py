"""Offline maintenance: python -m bot.maintenance {backup,check,restore,rotate,archive-reopen,archive-correct}."""
from __future__ import annotations
import argparse
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from .config import BASE_DIR, load_dotenv
from .storage import (ProcessLock, StorageError, backup, cipher_for, decrypt, encrypt, health,
                      integrity, version_of, private_dir, private_file, prune, flush_dir)

def connect(path):
    return sqlite3.connect(path.resolve().as_uri()+"?mode=rw",uri=True,timeout=5)

def damaged(exc):
    """Release v1.0 (BUG-37): SQLite says the file itself is damaged (not a database, malformed), as
    opposed to busy, an I/O error or a full disk, which stop a restore as before."""
    code=getattr(exc,"sqlite_errorcode",None)
    if code is None: return type(exc) is sqlite3.DatabaseError
    return (code & 0xFF) in (sqlite3.SQLITE_CORRUPT,sqlite3.SQLITE_NOTADB)

def prepare_restore(path,folder):
    """The live database before a restore: a verified copy of it and no WAL left (None), or the reason
    it is damaged. Release v1.0 (BUG-37): a damaged database used to stop the restore at that copy, and
    the owner had to move the files away by hand; now it is set aside as is (set_aside)."""
    checked=False
    try:
        # First without changing anything: a read-only connection neither checkpoints a WAL nor rolls a
        # journal back, so damaged files are set aside exactly as they were.
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as ro:
            integrity(ro)
        checked=True
    except StorageError as exc: return str(exc)
    except sqlite3.DatabaseError as exc:
        if damaged(exc): return f"SQLite: {exc}"
        # busy, a journal to roll back, a file it may not open: the read-write path below decides
    try:
        with closing(connect(path)) as old, old:
            if not checked:
                try: integrity(old)
                except StorageError as exc: return str(exc)
            backup(old,folder,"pre-restore")
            if old.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise StorageError("База занята")
            if old.execute("PRAGMA journal_mode=DELETE").fetchone()[0].lower() != "delete":
                raise StorageError("Не удалось получить эксклюзивный доступ")
    except sqlite3.DatabaseError as exc:
        if not damaged(exc): raise
        return f"SQLite: {exc}"
    return None

def set_aside(path,folder):
    """Release v1.0 (BUG-37): the damaged database files, as they are, go to <db>.backups/damaged-<UTC>/.
    The side files (-wal, -shm, -journal) go first, so that they never meet the restored copy; the main
    file is linked (or copied) there and then replaced by the restored copy in one step: the database
    path is never left empty."""
    private_dir(folder)
    aside=folder/("damaged-"+datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ"))
    aside.mkdir(mode=0o700)
    for suffix in ("-wal","-shm","-journal"):
        side=Path(str(path)+suffix)
        if side.exists(): os.replace(side,aside/(path.name+suffix))
    try: os.link(path,aside/path.name)
    except OSError: shutil.copy2(path,aside/path.name)
    flush_dir(aside); flush_dir(path.parent)
    return aside

def run(args):
    load_dotenv(BASE_DIR/".env")
    if args.action=="keygen":
        if not args.new_key_file: raise StorageError("Укажите --new-key-file")
        from cryptography.fernet import Fernet
        file=Path(args.new_key_file)
        fd=os.open(file,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
        with os.fdopen(fd,"wb") as out:
            out.write(Fernet.generate_key()+b"\n"); out.flush(); os.fsync(out.fileno())
        flush_dir(file.resolve().parent)
        print("Ключ создан в приватном файле; сохраните отдельно от SQLite.")
        return
    path=Path(args.db or os.getenv("DB_PATH") or BASE_DIR/"data/bot.db")
    if not path.is_absolute(): path=BASE_DIR/path
    path=path.resolve()
    if not path.exists() and args.action!="restore":
        raise StorageError("База не найдена")
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    folder=path.parent/(path.name+".backups")
    lock=ProcessLock(path)
    key=os.getenv("STEAM_ENCRYPTION_KEY") or None
    key_file=os.getenv("STEAM_ENCRYPTION_KEY_FILE") or None
    key_file=Path(key_file) if key_file else None
    if key_file and not key_file.is_absolute(): key_file=BASE_DIR/key_file
    try:
        if args.action=="restore":
            if not args.confirm or not args.source: raise StorageError("Требуется --source и --confirm")
            source=Path(args.source).resolve()
            if source==path or not source.is_file(): raise StorageError("Неверный источник")
            with closing(connect(source)) as src, src:
                ver=version_of(src)
                cipher=cipher_for(path,ver,key,key_file,generate=False) if ver else None
                health(src,cipher)
                damage=prepare_restore(path,folder) if path.exists() else None
                aside=None
                fd,name=tempfile.mkstemp(prefix=".restore-",dir=path.parent); os.close(fd)
                tmp=Path(name)
                try:
                    with sqlite3.connect(tmp) as dest:
                        src.backup(dest)
                        dest.execute("PRAGMA journal_mode=DELETE")
                        health(dest,cipher)
                    dest.close()
                    if damage: aside=set_aside(path,folder)
                    for suffix in ("-wal","-shm"):
                        if Path(str(path)+suffix).exists():
                            raise StorageError("Остались WAL/SHM; проверьте, что все процессы остановлены")
                    with tmp.open("rb") as f: os.fsync(f.fileno())
                    os.replace(tmp,path); private_file(path); flush_dir(path.parent)
                finally: tmp.unlink(missing_ok=True)
            if aside:
                print(f"Текущая база повреждена ({damage}); её файлы отложены как есть: {aside}")
            print("Восстановление проверено; на старте legacy будет мигрирована.")
            return
        with closing(connect(path)) as c, c:
            ver=version_of(c)
            cipher=cipher_for(path,ver,key,key_file,generate=False) if ver else None
            health(c,cipher)
            if args.action=="check":
                print(f"OK: schema={ver}")
            elif args.action=="backup":
                backup(c,folder,args.kind)
                if args.kind=="daily": prune(folder,max(1,int(os.getenv("BACKUP_KEEP","7"))))
                print("Проверенная резервная копия создана")
            elif args.action=="archive-correct":
                # Release v1.0 (BUG-03, ARC-05): the owner's correction of results of an archived Major.
                # Without --confirm a dry run: the plan and the checks, nothing written, no copy. With it
                # a verified copy of the database first, then one transaction (archive.correct).
                file=getattr(args,"file",None)
                if not args.major or not file: raise StorageError("Требуется --major и --file")
                from .archive import correct, correction_text
                try:
                    if Path(file).stat().st_size>1_000_000: raise StorageError("Файл исправления больше 1 МБ")
                    request=json.loads(Path(file).read_text(encoding="utf-8"))
                except json.JSONDecodeError as exc:
                    raise StorageError(f"Файл исправления не прочитан: это не JSON (строка {exc.lineno})") from None
                except (OSError,UnicodeError) as exc:
                    raise StorageError(f"Файл исправления не прочитан ({type(exc).__name__})") from None
                try:
                    print(correction_text(correct(c,args.major,request,dry=True)))
                    if not args.confirm:
                        print("Пробный прогон: ничего не изменено. Чтобы применить, повторите команду с --confirm.")
                        return
                    copy=backup(c,folder,"pre-archive-correct")
                    record=correct(c,args.major,request)
                except ValueError as exc: raise StorageError(f"Архив не изменён: {exc}") from None
                print(f"Итоги турнира «{args.major}» исправлены и пересчитаны.\n"
                      f"Копия базы до изменения: {copy.name}. Прежний текст записи: {record['backup']}; "
                      f"запись об операции: archive:corrected:{args.major}:{record['at']}; строка в журнале действий админ-панели.")
            elif args.action=="archive-reopen":
                # 1.4.1 (ARC-05): the owner's correction of a completely archived Major starts here
                # (docs/STABILITY_1.4.1.md). The bot is stopped (ProcessLock above), a verified copy
                # of the database is made first, the change is one transaction with its own record.
                if not args.confirm or not args.major: raise StorageError("Требуется --major и --confirm")
                from .archive import reopen
                try:
                    reopen(c,args.major,dry=True)
                    copy=backup(c,folder,"pre-archive-reopen")
                    record=reopen(c,args.major)
                except ValueError as exc: raise StorageError(f"Архив не изменён: {exc}") from None
                print(f"Запись архива «{args.major}» переоткрыта: итоги будут посчитаны заново при следующем запуске бота.\n"
                      f"Копия базы до изменения: {copy.name}. Прежний текст записи: {record['backup']}; "
                      f"запись об операции: archive:reopened:{args.major}:{record['at']}.")
            elif args.action=="rotate":
                if not args.confirm or not args.new_key_file or not cipher:
                    raise StorageError("Нужна схема 1 или 2, --new-key-file и --confirm")
                new=cipher_for(path,1,key_file=Path(args.new_key_file),generate=False)
                backup(c,folder,"pre-rotation")
                c.execute("PRAGMA secure_delete=ON")
                c.execute("BEGIN IMMEDIATE")
                # Release v1.0 (BUG-38): a new key is not a new link. The trigger steam_jobs_relink cancels
                # the waiting jobs of a link whose code changes, and re-encryption changes every code: the
                # trigger is set aside for the re-encryption and put back from its own stored definition,
                # in the same transaction.
                relink=c.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='steam_jobs_relink'").fetchone()
                if relink: c.execute("DROP TRIGGER steam_jobs_relink")
                for major,uid,token in c.execute("SELECT major,user_id,code_encrypted FROM steam_links").fetchall():
                    plain=decrypt(cipher,token)
                    converted=encrypt(new,plain)
                    if decrypt(new,converted)!=plain: raise StorageError("Ошибка ротации")
                    c.execute("UPDATE steam_links SET code_encrypted=? WHERE major=? AND user_id=?",(converted,major,uid))
                if relink: c.execute(relink[0])
                c.execute("UPDATE settings SET value=? WHERE key='storage:key_check'",(encrypt(new,"pickem-storage-v1"),))
                health(c,new)
                c.commit()
                c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                print("Ротация завершена. Укажите новый ключ в конфигурации до запуска; старый сохраните отдельно.")
    finally: lock.close()

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("action",choices=["backup","check","restore","rotate","keygen","archive-reopen","archive-correct"])
    p.add_argument("--db"); p.add_argument("--source"); p.add_argument("--new-key-file"); p.add_argument("--major")
    p.add_argument("--file",help="archive-correct: JSON file with the corrected results")
    p.add_argument("--confirm",action="store_true")
    p.add_argument("--kind",choices=["daily","pre-update"],default="daily")
    try: run(p.parse_args())
    except (StorageError,OSError,sqlite3.Error,ValueError) as exc:
        print("Операция остановлена: "+(str(exc) if isinstance(exc,StorageError) else type(exc).__name__),file=sys.stderr)
        return 1
    return 0
if __name__=="__main__": sys.exit(main())
