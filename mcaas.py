#!/usr/bin/env python

import argparse
import io
import os
import subprocess
import sys
import string
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, fields, replace, MISSING
from pathlib import Path
from types import UnionType
from typing import IO, Any, Never, Union, get_args, get_origin, get_type_hints
from psutil import Process, NoSuchProcess
import json
from urllib.request import urlopen, HTTPError
from urllib.error import HTTPError
import hashlib
import shutil
import tempfile

@dataclass
class Manifest:
	version : str
	""" The version string of the currently installed jar """
	service : str|None = None
	""" The SystemD service name the server uses. None if SystemD is not used. """
	jre : str|None = None
	""" Path to the JRE to use. Omit to use the one in PATH instead. """

MANIFEST_FILE = Path(".mcaas")
""" The file used to track server metadata """

PID_FILE = Path("mcaas.pid")
""" The PID file used in standalone mode """

JAR_FILE = Path("server.jar")
""" The executed jar """

MODS_DIR = Path("mods")
""" The directory fabric uses for mods """

ESCAPES = { "n": "\n", "r": "\r", "t": "\t", "f": "\f" }
""" The escape sequences that do not stand for themselves """

def parseConfig(file : io.TextIOBase) -> dict[str,str]:
	"""	Reads a key=value config file, in Java's properties format, i.e.
		'#' and '!' comments; '=', ':', or whitespace separators; escape sequences and line continuations.
		Later entries silently override earlier ones. """
	conf = {}
	key = None
	token = ""

	def skipIndent() -> str:
		""" Skips the non-breaking whitespace. Returns the next character, or '' at EOF. """
		c = file.read(1)
		while c and c in " \t\f":
			c = file.read(1)
		return c

	def flush():
		""" Stores the entry that was just read, if any """
		nonlocal key, token
		if key is not None:
			conf[key] = token
		elif token:
			# a line without a separator is a key with an empty value
			conf[token] = ""
		key, token = None, ""

	c = file.read(1)

	while c:
		if c == "\\":
			e = file.read(1)

			if e == "u":
				# int() would also accept signs, underscores and padding
				digits = file.read(4)
				if len(digits) != 4 or not all(d in string.hexdigits for d in digits):
					raise ValueError(f"Malformed \\u escape: {digits!r}")
				token += chr(int(digits, 16))
			elif e == "\n":
				# a line continuation, which also eats the next line's indentation
				c = skipIndent()
				continue
			else:
				# an escape at the end of input continues into nothing, so "" is dropped
				token += ESCAPES.get(e, e)
		elif c == "\n":
			flush()
		elif key is None and not token and (c.isspace() or c in "#!"):
			# this is either the indentation before a key, or a comment, which is
			# only recognized at the start of a logical line
			if c in "#!":
				while c and c != "\n":
					c = file.read(1)
				continue
		elif key is None and (c in "=:" or c.isspace()):
			explicit = c in "=:"
			key, token = token, ""
			c = skipIndent()

			# a whitespace separator may still be followed by an explicit one
			if not explicit and c in ("=", ":"):
				c = skipIndent()

			continue
		else:
			token += c

		c = file.read(1)

	flush()
	return conf

def fromConfig[T](cls : type[T], conf : dict[str,str], what : str = "config file") -> T:
	"""	Instantiates a dataclass from a parsed config file. Every field is read from the
		entry of the same name, and fields that have a default may be omitted.
		Only str fields are supported. """
	hints = get_type_hints(cls)
	kwargs = {}

	for field in fields(cls):
		if field.name not in conf:
			if field.default is MISSING and field.default_factory is MISSING:
				raise ValueError(f"Malformed {what}: Missing '{field.name}' key")
			continue

		kind = hints[field.name]

		# an optional field is written as a union with None, and read as its other type
		if get_origin(kind) in (Union, UnionType):
			union = [ a for a in get_args(kind) if a is not type(None) ]

			if len(union) == 1:
				kind = union[0]

		if kind is not str:
			name = kind.__name__ if isinstance(kind, type) else kind
			raise TypeError(f"Cannot read {cls.__name__}.{field.name} of type {name}, only str fields are supported")

		kwargs[field.name] = conf[field.name]

	superfluous = conf.keys() - { field.name for field in fields(cls) }

	if superfluous:
		raise ValueError(f"Malformed {what}: Superfluous keys {', '.join(sorted(superfluous))}")

	return cls(**kwargs)

def error(msg : str) -> Never:
	print(msg, file=sys.stderr)
	sys.exit(1)

def readManifest() -> Manifest|None:
	""" Reads the manifest of the server in the working directory, or None if it has none """
	try:
		with MANIFEST_FILE.open("r") as f:
			conf = parseConfig(f)
	except FileNotFoundError:
		return None

	return fromConfig(Manifest, conf, "manifest file")

@contextmanager
def atomicWrite(path : Path, mode : str = "w+b") -> Iterator[IO[Any]]:
	""" Overwrites `path` atomically by providing a temporary buffer file that is then swapped in. """
	# the temp file shares a directory with its target, so it is on the same filesystem
	fd, tmpName = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".part")
	tmpPath = Path(tmpName)

	try:
		with open(fd, mode) as f:
			yield f

		try:
			perm = path.stat().st_mode & 0o777
		except FileNotFoundError:
			perm = 0o644

		# mkstemp creates the file private, but other users may need to read the target
		os.chmod(tmpPath, perm)
		# a rename leaves an already-open handle on the old file untouched
		os.replace(tmpPath, path)
	finally:
		# after a successful replace the temp file is already gone
		tmpPath.unlink(missing_ok=True)

def writeManifest(manifest : Manifest) -> None:
	""" Overwrites the manifest file """
	with atomicWrite(MANIFEST_FILE, "w") as f:
		for field,val in vars(manifest).items():
			if val is not None:
				print(f"{field}={val}", file=f)

def readProperties() -> dict[str,str]|None:
	try:
		with Path("server.properties").open("r") as f:
			return parseConfig(f)
	except FileNotFoundError:
		return None

def getRunningProcess(m : Manifest) -> Process|None:
	""" Reports the PID of the running server instance, if any """

	if m.service is None:
		try:
			fileTime = PID_FILE.stat().st_mtime
			pid = int(PID_FILE.read_text())
		except FileNotFoundError:
			return None
		except ValueError:
			# FIXME: Create + Write not atomic; so this could race with a concurrent start
			print("WARN: Malformed PID file!", file=sys.stderr)
			PID_FILE.unlink(missing_ok=True)
			return None

		try:
			p = Process(pid)
		except NoSuchProcess:
			# stale PID file
			PID_FILE.unlink(missing_ok=True)
			return None
		
		# a server writes its own PID file, so it must predate that file
		if p.create_time() > fileTime:
			PID_FILE.unlink(missing_ok=True)
			return None

		return p
	else:
		query = [ "systemctl", "show", "--property", "MainPID", "--property", "LoadState", m.service ]

		try:
			out = subprocess.run(query, capture_output=True, text=True, check=True)
		except FileNotFoundError:
			error("systemctl is not available")
		except subprocess.CalledProcessError as e:
			error(f"Cannot query SystemD service '{m.service}': {e.stderr.strip()}")

		# systemctl prints one KEY=VALUE per line, in an order it does not promise
		shown = dict( l.split('=', 1) for l in out.stdout.splitlines() if '=' in l )

		if shown.get("LoadState") == "not-found":
			error(f"There is no SystemD service named '{m.service}'")

		pid = int(shown.get("MainPID") or 0)

		if pid == 0:
			# the service is loaded, but not running
			return None
		
		try:
			return Process(pid)
		except NoSuchProcess:
			print("WARN: Lost race condition against SystemD! Likely due to concurrent start/stop", file=sys.stderr)
			return None

def start():
	""" Starts the server. Does not daemonize, runs until the server is stopped """
	manifest = readManifest()

	if manifest is None:
		error("Not a mcaas directory")
	if manifest.service is None and getRunningProcess(manifest) is not None:
		error("Server already running")

	props = readProperties()

	if props is None:
		error("No server.properties found")
	if props.get('enable-rcon') != 'true' or not props.get('rcon.password'):
		error("RCON is not configured")

	jreArgs = []

	try:
		jreArgs = Path("jre_args").read_text().split()
	except FileNotFoundError:
		pass

	if manifest.service is None:
		PID_FILE.write_text(str(os.getpid()))

	# just in case anything is left in buffer before exec
	sys.stderr.flush()
	sys.stdout.flush()

	os.execvp(manifest.jre or "java", ["java", *jreArgs, "-jar", str(JAR_FILE), "nogui"])

def stop():
	""" Performs graceful shutdown of the server. In standalone mode, blocks until the server is actually stopped. """
	manifest = readManifest()

	if manifest is None:
		error("Not a mcaas directory")

	proc = getRunningProcess(manifest)

	if proc is None:
		error("Server not running")

	execute(["stop"]) # TODO: use lower-level RCON operation here

	if manifest.service is None:
		proc.wait()
		# TODO: timeout-kill-loop
		PID_FILE.unlink(missing_ok=True)

def update(version : str, force : bool):
	""" Changes the installed game version """
	old = readManifest()

	if old is None and not force:
		error("Not a mcaas directory")
	if old is not None and getRunningProcess(old) is not None:
		error("Stop the server before updating")

	game,_,mod = version.partition('+')

	match mod:
		case '':
			with urlopen("https://piston-meta.mojang.com/mc/game/version_manifest_v2.json", timeout=10) as r:
				index = json.load(r)
			
			match game:
				case 'latest' | 'latest_release':
					game = index["latest"]["release"]
				case 'latest_snapshot':
					game = index["latest"]["snapshot"]

			version = game # normalize 'latest' and e.g. '1.20.1+'
			url = next((e["url"] for e in index["versions"] if e["id"] == game), None)

			if url is None:
				# This is also hit if Mojang screws up the manifest and pins a non-existent latest entry
				error(f"Minecraft version '{game}' does not exist")

			with urlopen(url, timeout=10) as r:
				metadata : dict[str,Any] = json.load(r)

			dl = metadata["downloads"].get("server")

			if dl is None:
				error(f"Mojang does not publish a server for version {game}")

			# Double-check an existing server jar but skip download
			if old is not None and old.version == game:
				try:
					with JAR_FILE.open('rb') as f:
						digest = hashlib.file_digest(f, "sha1").hexdigest()
					
					if digest == dl["sha1"]:
						print(f"Server already at version {game}")
						return
				except FileNotFoundError:
					pass # silently ignore missing JAR

			# TODO: metadata also has recommended JVM args, maybe copy those in future
			# a failed checksum leaves the block early, so a running server keeps its old jar
			with atomicWrite(JAR_FILE) as tmp:
				with urlopen(dl["url"], timeout=10) as r:
					shutil.copyfileobj(r, tmp)

				# seeking also flushes, so the digest covers the whole download
				tmp.seek(0)

				if hashlib.file_digest(tmp, "sha1").hexdigest() != dl["sha1"]:
					error("Downloaded jar did not match checksum!")
		
		case 'fabric':
			if game in ("latest", "latest_release", "latest_snapshot"):
				with urlopen("https://meta.fabricmc.net/v2/versions/game", timeout=10) as r:
					index = json.load(r)
				match game:
					case "latest" | "latest_release":
						game = next(e["version"] for e in index if e["stable"])
					case "latest_snapshot":
						game = next(e["version"] for e in index)
				version = f"{game}+{mod}"

			with atomicWrite(JAR_FILE) as tmp:
				try:
					with urlopen(f"https://meta.fabricmc.net/v2/versions/loader/{game}/stable/stable/server/jar", timeout=10) as f:
						shutil.copyfileobj(f, tmp)
				except HTTPError as e:
					error(f"Could not fetch fabric jar: Status {e.code} {e.read().decode()}")

			# that jar is a thin shim that will pull the actual jar on next start
			# FIXME: should we force-fetch that now? --initSettings doesn't start server but creates config files.
			# We might also want to explicitly pin the fabric version e.g. `26.4+fabric@0.20.1`
		
		# In future we might also support optifine/(neo)forge here
		case _:
			error(f"Unsupported version suffix '{mod}'")

	if old is None:
		writeManifest(Manifest(version = version))
		print(f"Installed version {version}")
	else:
		writeManifest(replace(old, version = version))
		print(f"Updated version {old.version} -> {version}")

		if mod and MODS_DIR.is_dir() and any(MODS_DIR.iterdir()):
			print("WARN: You have an existing mods folder that is most likely out of date and may prevent the server from starting!")

def backup():
	""" Creates a timestamped world backup """
	raise NotImplementedError

def restore(timestamp : str):
	""" Restores a backup created by backup """
	raise NotImplementedError

def execute(words : list[str]):
	""" Runs a single Minecraft command on the server """
	raise NotImplementedError

def echo(words : list[str]):
	""" Echoes to in-game chat. If no message is given, echoes stdin (line-buffered) instead """
	raise NotImplementedError

def shell():
	""" Opens an interactive command prompt to the server. Also received in-game chat and command responses """
	raise NotImplementedError

class ChangeDir(argparse.Action):
	""" An argparse action that changes the working directory to its argument """

	def __call__(self, parser, namespace, values, option_string = None):
		try:
			os.chdir(values)
		except OSError as e:
			parser.error(f"cannot enter '{values}': {e.strerror}")

def parser() -> argparse.ArgumentParser:
	""" Builds the mcaas argument parser """
	p = argparse.ArgumentParser(prog="mcaas", usage="mcaas [options...] <command>")

	p.add_argument("-d", "--dir", action=ChangeDir, default=argparse.SUPPRESS, metavar="DIR",
		help="Looks in the given directory instead of the working directory for server files")

	sub = p.add_subparsers(dest="command", required=True, metavar="<command>")

	sub.add_parser("start", help=start.__doc__).set_defaults(run=start)
	sub.add_parser("stop", help=stop.__doc__).set_defaults(run=stop)

	updateCmd = sub.add_parser("update", help=update.__doc__)
	updateCmd.set_defaults(run=update)
	updateCmd.add_argument("-f", "--force", action="store_true", 
		help="Also operate on directories that do not look like current mcaas installs. (e.g. empty ones)")
	updateCmd.add_argument("version", 
		help="Game version to install. '+fabric' is accepted as suffix to also install fabric mod loader")

	sub.add_parser("backup", help=backup.__doc__).set_defaults(run=backup)

	restoreCmd = sub.add_parser("restore", help=restore.__doc__)
	restoreCmd.set_defaults(run=restore)
	restoreCmd.add_argument("timestamp", help="Timestamp of the backup to restore")

	# exec and echo pass their arguments through verbatim, including leading dashes
	execCmd = sub.add_parser("exec", usage="mcaas [options...] exec <command...>", help=execute.__doc__)
	execCmd.set_defaults(run=execute)
	execCmd.add_argument("words", nargs=argparse.REMAINDER, metavar="command...", help="Concatenated to form the command to run")

	echoCmd = sub.add_parser("echo", usage="mcaas [options...] echo [message...]", help=echo.__doc__)
	echoCmd.set_defaults(run=echo)
	echoCmd.add_argument("words", nargs=argparse.REMAINDER, metavar="message...",
		help="Message to echo. If omitted, stdin is echoed instead")

	sub.add_parser("shell", help=shell.__doc__).set_defaults(run=shell)

	return p

def parseArgs(argv : list[str]|None = None) -> argparse.Namespace:
	""" Parses command line arguments. Exits on malformed input or if --help was given. """
	p = parser()
	args = p.parse_args(argv)

	# argparse keeps the '--' that lets a passed-through message start with a dash
	if args.command in ("exec", "echo") and args.words[:1] == ["--"]:
		args.words = args.words[1:]

	if args.command == "exec" and not args.words:
		p.error("exec needs a command to run")

	return args

if __name__ == "__main__":
	args = vars(parseArgs())
	run = args.pop("run")
	del args["command"]

	run(**args)
