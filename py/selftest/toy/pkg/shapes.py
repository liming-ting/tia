class Shape:
    sides = 4

    def describe(self):
        return "%s with %d sides" % (type(self).__name__, self.sides)


class Circle(Shape):
    sides = 0
