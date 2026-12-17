#!/usr/bin/env python

import argparse
import os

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