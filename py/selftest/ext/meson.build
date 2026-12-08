project('ext', 'c', 'cython')
py = import('python').find_installation()
py.extension_module('_speed', 'cpkg/_speed.pyx', subdir: 'cpkg', include_directories: 'csrc', install: true)
configure_file(input: 'cpkg/table.dat', output: 'table.h', copy: true)
