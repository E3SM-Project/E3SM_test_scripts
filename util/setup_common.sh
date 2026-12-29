umask 002

if [ -z "$FORCE_REPO_PATH" ]; then
  if [ -d $SCRIPTROOT/../E3SM ]; then
    FOUND_REPO_NAME=E3SM
  elif [ -d $SCRIPTROOT/../ACME ]; then
    FOUND_REPO_NAME=ACME
  else
    # Not certain this is the best way to handle this...
    echo "Could not find the E3SM repo"
    exit 1
  fi
  export E3SMREPO=$SCRIPTROOT/../${FOUND_REPO_NAME}
else
  export E3SMREPO=$SCRIPTROOT/../${FORCE_REPO_PATH}
fi

export CIME_MODEL=e3sm

if [ -f $E3SMREPO/cime_config/scripts/jenkins_script ]; then
  PATH_TO_JENKINS=$E3SMREPO/cime_config/scripts/jenkins_script
elif [ -f $E3SMREPO/cime/CIME/Tools/jenkins_script ]; then
  PATH_TO_JENKINS=$E3SMREPO/cime/CIME/Tools/jenkins_script
else
  PATH_TO_JENKINS=$E3SMREPO/cime/scripts/Tools/jenkins_script
fi

# Drop-in replacement for RUNSCRIPT that feeds test jobs into a queue with a
# per-user job limit (e.g. debug). See util/throttled_jenkins_job.py
PATH_TO_THROTTLED=$SCRIPTROOT/util/throttled_jenkins_job.py
# Drop-in replacement for RUNSCRIPT that submits test jobs normally and moves
# pending ones into a queue with a per-user job limit (e.g. debug) as slots
# become available. See util/debug_mover_jenkins_job.py
PATH_TO_MOVER=$SCRIPTROOT/util/debug_mover_jenkins_job.py

if [ -z "$DEBUG" ]; then
  export RUNSCRIPT=$PATH_TO_JENKINS
  export THROTTLED_RUNSCRIPT=$PATH_TO_THROTTLED
  export MOVER_RUNSCRIPT=$PATH_TO_MOVER
else
  export RUNSCRIPT="echo $PATH_TO_JENKINS"
  export THROTTLED_RUNSCRIPT="echo $PATH_TO_THROTTLED"
  export MOVER_RUNSCRIPT="echo $PATH_TO_MOVER"
fi
chmod -R a+rX $E3SMREPO || echo "Some chmods failed"

# Clear stale pyc files
PYC_CACHES=$(find $E3SMREPO -name "*.pyc")
if [[ ! -z "$PYC_CACHES" ]]; then
   /bin/rm $PYC_CACHES || echo "Some pyc removals failed"
fi

machine_custom_setup=$SCRIPTROOT/util/${CIME_MACHINE}_setup.sh
if [ -e $machine_custom_setup ]; then
  source $machine_custom_setup
fi
