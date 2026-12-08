import cmd


class Shell(cmd.Cmd):
    def do_greet(self, arg):
        """Greet someone."""
        self.stdout.write("hello %s\n" % arg)
