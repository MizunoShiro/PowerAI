#!/bin/bash 
#/home/ANT.AMAZON.COM/zhoud/battery-historian/battery-historian.sh 
#
 
function d_start ( ) 
{ 
	echo  "battery-historian: starting service" 
    cd /home/ANT.AMAZON.COM/zhoud/battery-historian/
	./battery-historian --pidfile=/tmp/battery-historian.pid &
	sleep  5 
	echo  "PID is $(cat /tmp/battery-historian.pid)" 
}
 
function d_stop ( ) 
{ 
	echo  "battery-historian: stopping Service (PID = $(cat /tmp/battery-historian.pid) )" 
	kill $(cat /tmp/battery-historian.pid) 
	rm  /tmp/battery-historian.pid
 }
 
function d_status ( ) 
{ 
	ps  -ef  |  grep battery-historian |  grep  -v  grep 
	echo  "PID indicate indication file $(cat /tmp/battery-historian.pid 2> / dev / null) " 
}
 
# Some Things That run always 
touch  /var/lock/battery-historian
 
# Management instructions of the service 
case  "$1"  in 
	start )
		d_start
		;; 
	stop )
		d_stop
		;; 
	reload )
		d_stop
		sleep  1
		d_start
		;; 
	status )
		d_status
		;; 
	* ) 
	echo  "Usage: $0 {start | stop | reload | status}" 
	exit  1 
	;; 
esac
 
exit  0
