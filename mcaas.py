#!/usr/bin/env python

import argparse
import io
import os
import string
from dataclasses import dataclass
from pathlib import Path

@dataclass
class Manifest:
	version : str
	""" The version string of the currently installed jar """
	service : str|None
	""" The SystemD service name the server uses. None if SystemD is not used. """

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

def readManifest() -> Manifest|None:
	""" Reads mcaas's own manifest file, or returns None if the current dir has none """
	try:
		with Path(".mcaas").open("r") as f:
			conf = parseConfig(f)
	except FileNotFoundError:
		return None

	version = conf.pop("version", None)

	if version is None:
		raise ValueError("Malformed manifest file: Missing 'version' key")

	service = conf.pop("service", None)

	if conf:
		raise ValueError(f"Malformed manifest file: Superfluous keys {', '.join(conf)}")

	return Manifest(version, service)

def start():
	""" Starts the server. Does not daemonize, runs until the server is stopped """
	raise NotImplementedError

def stop():
	""" Performs graceful shutdown of the server. Blocks until the server is actually stopped """
	raise NotImplementedError

def update(version : str, force : bool):
	""" Changes the installed game version """
	raise NotImplementedError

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