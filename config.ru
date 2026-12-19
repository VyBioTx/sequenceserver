require 'sequenceserver'

SequenceServer.init
# Serves the UI under SEQUENCESERVER_ROOT_PATH (default '/sequenceserver').
run SequenceServer.app
